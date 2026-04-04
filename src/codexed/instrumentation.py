"""OpenTelemetry instrumentation for Codex turns via logfire.

All instrumentation is driven from the event loop — no hooks, no thread-locals.
The ``TurnState`` class manages span lifecycle based on streaming events.

Requires the ``logfire`` package (optional dependency).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from logfire._internal.integrations.llm_providers.semconv import (
    CONVERSATION_ID,
    ERROR_TYPE,
    OPERATION_NAME,
    TOOL_CALL_ARGUMENTS,
    TOOL_CALL_ID,
    TOOL_CALL_RESULT,
    TOOL_NAME,
)
from mcp.types import TextContent
from opentelemetry import context as context_api, trace as trace_api

from codexed.models import McpToolCallError, McpToolCallResult, ThreadItem
from codexed.models.thread_item import (
    ThreadItemCollabAgentToolCall,
    ThreadItemCommandExecution,
    ThreadItemDynamicToolCall,
    ThreadItemFileChange,
    ThreadItemImageView,
    ThreadItemMcpToolCall,
    ThreadItemWebSearch,
)


ToolItem = (
    ThreadItemCommandExecution
    | ThreadItemMcpToolCall
    | ThreadItemDynamicToolCall
    | ThreadItemWebSearch
    | ThreadItemFileChange
    | ThreadItemImageView
    | ThreadItemCollabAgentToolCall
)


if TYPE_CHECKING:
    from logfire._internal.main import Logfire, LogfireSpan

    from codexed.models import TokenUsageBreakdown
    from codexed.models.event_data import ItemCompletedData, TurnCompletedData


class TurnState:
    """Per-turn instrumentation state.

    Created at the start of ``turn_stream_instrumented`` and driven entirely
    by events yielded from the event stream.
    """

    def __init__(
        self,
        *,
        logfire: Logfire,
        root_span: LogfireSpan,
        prompt: str | None = None,
    ) -> None:
        self.logfire = logfire
        self.root_span = root_span
        self.active_item_spans: dict[str, LogfireSpan] = {}
        self._prompt = prompt

    # -- Item lifecycle ------------------------------------------------------

    def handle_item_started(self, item: ThreadItem) -> None:
        """Open a span when a tool-like item starts."""
        if not isinstance(item, ToolItem):
            return

        otel_span = self.root_span._span  # pyright: ignore[reportPrivateUsage]
        if otel_span is None:
            return

        span_name = f"execute_tool {item.type}"

        parent_ctx = trace_api.set_span_in_context(otel_span)
        token = context_api.attach(parent_ctx)
        try:
            span = self.logfire.span(span_name)
            attrs: dict[str, Any] = {
                OPERATION_NAME: "execute_tool",
                TOOL_NAME: item.type,
                TOOL_CALL_ID: item.id,
            }
            if item.inferred_arguments is not None:
                attrs[TOOL_CALL_ARGUMENTS] = item.inferred_arguments
            span.set_attributes(attrs)
            span._start()  # pyright: ignore[reportPrivateUsage]
            self.active_item_spans[item.id] = span
        finally:
            context_api.detach(token)

    def handle_item_completed(self, data: ItemCompletedData) -> None:
        """Close the span for a completed item."""
        item = data.item
        span = self.active_item_spans.pop(item.id, None)
        if span is None:
            return

        result_text, is_error = _extract_item_result(item)
        if is_error:
            span.set_attribute(ERROR_TYPE, result_text or "unknown_error")
            span.set_level("error")
        elif result_text:
            span.set_attribute(TOOL_CALL_RESULT, result_text)

        # Record duration if available
        if duration := getattr(item, "duration_ms", None):
            span.set_attribute("duration_ms", duration)

        span._end()  # pyright: ignore[reportPrivateUsage]

    # -- Turn lifecycle ------------------------------------------------------

    def handle_turn_completed(self, data: TurnCompletedData) -> None:
        """Record turn completion data onto the root span."""
        turn = data.turn
        self.root_span.set_attribute(CONVERSATION_ID, data.thread_id)

        if turn.error:
            self.root_span.set_attribute(ERROR_TYPE, turn.error.message)
            self.root_span.set_level("error")

    def record_usage(self, usage: TokenUsageBreakdown) -> None:
        """Record token usage onto the root span."""
        self.root_span.set_attributes({
            "gen_ai.usage.input_tokens": usage.input_tokens,
            "gen_ai.usage.output_tokens": usage.output_tokens,
            "gen_ai.usage.cache_read_input_tokens": usage.cached_input_tokens,
        })

    def close(self) -> None:
        """End any orphaned item spans."""
        for span in self.active_item_spans.values():
            span._end()  # pyright: ignore[reportPrivateUsage]
        self.active_item_spans.clear()


def _extract_item_result(item: ThreadItem) -> tuple[str | None, bool]:  # noqa: PLR0911
    """Extract result text and error status from a completed item."""
    match item:
        case ThreadItemCommandExecution():
            is_error = item.status == "failed" or (item.exit_code not in (0, None))
            return item.aggregated_output, is_error
        case ThreadItemMcpToolCall(error=McpToolCallError(message=message)):
            return message, True
        case ThreadItemMcpToolCall(result=McpToolCallResult(content=content)):
            texts = [b.text for b in content if isinstance(b, TextContent)]
            return " ".join(texts)[:500] if texts else None, False
        case ThreadItemDynamicToolCall(success=success, status=status, content_items=content_items):
            is_error = success is False or status == "failed"
            texts = [str(c) for c in content_items or []]
            return " ".join(texts)[:500], is_error
        case ThreadItemFileChange(status=status):
            is_error = status == "failed"
            paths = ", ".join(c.path for c in item.changes)
            return paths, is_error
        case ThreadItemCollabAgentToolCall(status=status):
            is_error = status == "failed"
            return None, is_error
        case ThreadItemWebSearch() | _:
            return None, False
