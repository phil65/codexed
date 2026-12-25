"""Codex session — runtime handle for an active thread."""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence  # noqa: TC003
import copy
import logging
from typing import TYPE_CHECKING, Any, Unpack, assert_never
from warnings import deprecated

from mcp.types import CallToolResult
from pydantic import BaseModel, TypeAdapter

from codexed.client.realtime import DEFAULT_START_TIMEOUT, RealtimeSession
from codexed.exceptions import CodexRequestError, TransportClosedError, TurnFailedError
from codexed.helpers import kebab_to_camel
from codexed.models import (
    DangerFullAccessSandboxPolicy,
    ErrorMessage,
    ErrorNotification,
    ExternalSandboxSandboxPolicy,
    McpResourceReadParams,
    McpResourceReadResponse,
    McpServerToolCallParams,
    McpServerToolCallResponse,
    ReadOnlySandboxPolicy,
    ReviewStartParams,
    ReviewStartResponse,
    SandboxPolicy,
    TextUserInput,
    ThreadArchiveParams,
    ThreadCompactStartParams,
    ThreadEnvironmentAttachParams,
    ThreadInjectItemsParams,
    ThreadMemoryModeSetParams,
    ThreadReadResponse,
    ThreadRealtimeListParams,
    ThreadRealtimeListResponse,
    ThreadRevertParams,
    ThreadRevertResponse,
    ThreadSampleParams,
    ThreadSampleResponse,
    ThreadSetNameParams,
    ThreadShellCommandParams,
    ThreadTokenUsageUpdatedEvent,
    ThreadTokenUsageUpdatedNotification,
    ThreadTurnsListResponse,
    ThreadUnarchiveParams,
    ThreadUnarchiveResponse,
    ThreadUnsubscribeParams,
    ThreadUnsubscribeResponse,
    TurnCompletedData,
    TurnCompletedEvent,
    TurnInterruptParams,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    TurnSteerResponse,
    WarningNotification,
    WorkspaceWriteSandboxPolicy,
)
from codexed.models.mcp_server import ResourceContents
from codexed.models.v2_protocol import (
    GuardianWarningNotification,
    ThreadApproveGuardianDeniedActionParams,
    ThreadGuardianReviewParams,
    ThreadGuardianReviewResponse,
    ThreadSampleCancelParams,
)


if TYPE_CHECKING:
    from openai.types.responses import ResponseItem

    from codexed.client import CodexClient
    from codexed.client.realtime import RealtimeStartOptions
    from codexed.models import (
        ApprovalsReviewer,
        AskForApproval,
        CodexEvent,
        CollaborationMode,
        CustomToolCallResponseItem,
        FunctionCallResponseItem,
        GuardianRootEvidence,
        McpServerConfig,
        Personality,
        RealtimeOutputModality,
        ReasoningEffort,
        ReasoningSummary,
        ReviewDelivery,
        ReviewTarget,
        SandboxMode,
        SortDirection,
        ThreadMemoryMode,
        ThreadRealtimeOrder,
        ThreadRealtimeStartTransport,
        ThreadResponse,
        ThreadSource,
        ThreadTokenUsage,
        ToolConfig,
        Turn,
        TurnEnvironmentParams,
        TurnItemsView,
        UserInput,
    )

logger = logging.getLogger(__name__)

ABANDONED_TURN_INTERRUPT_TIMEOUT = 5.0
"""Seconds a cancelled or abandoned turn stream waits for its ``turn/interrupt``."""


def _resolve_json_pointer(root: dict[str, Any], ref: str) -> dict[str, Any]:
    """Resolve an internal JSON Pointer ``$ref`` (e.g. ``#/$defs/Foo``) inside ``root``."""
    if not ref.startswith("#/"):
        raise ValueError(f"Unsupported external $ref in structured output schema: {ref}")
    target: Any = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or part not in target:
            raise ValueError(f"Unresolvable $ref in structured output schema: {ref}")
        target = target[part]
    if not isinstance(target, dict):
        raise TypeError(f"Expected $ref {ref} to resolve to an object schema")
    return target


def _ensure_strict_node(
    node: dict[str, Any],
    *,
    root: dict[str, Any],
    seen_refs: frozenset[str],
) -> dict[str, Any]:
    """Transform one JSON Schema node in place to satisfy OpenAI strict structured outputs."""
    for defs_key in ("$defs", "definitions"):
        defs = node.get(defs_key)
        if isinstance(defs, dict):
            for def_name, def_schema in list(defs.items()):
                if isinstance(def_schema, dict):
                    defs[def_name] = _ensure_strict_node(def_schema, root=root, seen_refs=seen_refs)

    node.pop("default", None)
    # Pydantic checks both when it parses the answer
    node.pop("uniqueItems", None)  # of a set
    if "oneOf" in node and "anyOf" not in node:  # of a discriminated union
        node["anyOf"] = node.pop("oneOf")
        node.pop("discriminator", None)

    ref = node.get("$ref")
    if isinstance(ref, str) and len(node) > 1:
        if ref in seen_refs:  # Recursive model: nothing to inline, but no siblings either
            return {"$ref": ref}
        resolved = copy.deepcopy(_resolve_json_pointer(root, ref))
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        merged = {**resolved, **siblings}
        return _ensure_strict_node(merged, root=root, seen_refs=seen_refs | {ref})

    if "additionalProperties" in node and node["additionalProperties"] is not False:
        msg = (
            "Strict structured output schemas require `additionalProperties: false` "
            "(arbitrary mappings like `dict[str, ...]` or `extra='allow'` are not supported)"
        )
        raise ValueError(msg)

    properties = node.get("properties")
    if node.get("type") == "object" or isinstance(properties, dict):
        node["additionalProperties"] = False
        if isinstance(properties, dict):
            node["required"] = list(properties.keys())
            node["properties"] = {
                key: _ensure_strict_node(val, root=root, seen_refs=seen_refs)
                if isinstance(val, dict)
                else val
                for key, val in properties.items()
            }

    items = node.get("items")
    if isinstance(items, dict):
        node["items"] = _ensure_strict_node(items, root=root, seen_refs=seen_refs)

    for list_key in ("prefixItems", "anyOf", "oneOf"):
        variants = node.get(list_key)
        if isinstance(variants, list):
            node[list_key] = [
                _ensure_strict_node(v, root=root, seen_refs=seen_refs) if isinstance(v, dict) else v
                for v in variants
            ]

    all_of = node.get("allOf")
    if isinstance(all_of, list):
        if len(all_of) == 1 and isinstance(all_of[0], dict):
            expanded = _ensure_strict_node(all_of[0], root=root, seen_refs=seen_refs)
            node.pop("allOf")
            node.update(expanded)
        else:
            node["allOf"] = [
                _ensure_strict_node(v, root=root, seen_refs=seen_refs) if isinstance(v, dict) else v
                for v in all_of
            ]

    return node


def _to_strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a strict-mode copy of a Pydantic-generated JSON Schema."""
    strict = copy.deepcopy(schema)
    return _ensure_strict_node(strict, root=strict, seen_refs=frozenset())


class Session:
    """Runtime handle for an active Codex thread.

    Wraps a :class:`CodexClient` and a ``thread_id`` so that every
    thread-scoped operation can be called without passing the ID again.

    Returned by :meth:`CodexClient.thread_start`,
    :meth:`CodexClient.thread_resume`, and :meth:`CodexClient.thread_fork`.

    Example::

        session = await client.thread_start(cwd="/my/project")
        async for event in session.turn_stream("Explain this repo"):
            ...
        await session.set_name("exploration")
    """

    def __init__(self, client: CodexClient, response: ThreadResponse) -> None:
        self._client = client
        self.response = response
        self.usage: ThreadTokenUsage | None = None

    @property
    def thread_id(self) -> str:
        """The underlying thread ID."""
        return self.response.thread.id

    # -- Turn operations -----------------------------------------------------

    async def turn_stream(
        self,
        user_input: str | Sequence[UserInput],
        *,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        cwd: str | None = None,
        sandbox_policy: SandboxMode | SandboxPolicy | None = None,
        output_schema: dict[str, Any] | type[Any] | None = None,
        personality: Personality | None = None,
        service_tier: str | None = None,
        summary: ReasoningSummary | None = None,
        collaboration_mode: CollaborationMode | None = None,
        responsesapi_client_metadata: dict[str, Any] | None = None,
        environments: list[TurnEnvironmentParams] | None = None,
        permissions: str | None = None,
    ) -> AsyncIterator[CodexEvent]:
        """Start a turn and stream events.

        Args:
            user_input: User input as string or list of input items (text/image)
            model: Optional model override for this turn
            effort: Optional reasoning effort override
            approval_policy: Optional approval policy
            approvals_reviewer: Where approval requests are routed for review
            cwd: Optional working directory override for this and subsequent turns
            sandbox_policy: Optional sandbox mode or policy dict
            output_schema: Optional JSON Schema dict or Pydantic type to constrain output
            personality: Optional personality override
            service_tier: Optional service tier (fast/flex)
            summary: Optional reasoning summary mode
            collaboration_mode: Optional collaboration mode preset (experimental)
            responsesapi_client_metadata: Optional turn-scoped Responses API client metadata.
            environments: Optional list of environment variables to set for this turn.
            permissions: Named permissions profile ID (cannot be combined with sandbox)

        Yields:
            CodexEvent: Streaming events from the turn

        A final ``error`` event is yielded, then raised as :class:`TurnFailedError`. One
        with ``will_retry=True`` (a stream error Codex retries on its own) is only yielded.
        Cancelling the consumer, or closing the stream before ``turn/completed``,
        interrupts the turn (``turn/interrupt``).
        """
        # Handle output_schema - convert type to JSON Schema if needed
        match output_schema:
            case None:
                schema_dict: dict[str, Any] | None = None
            case dict():
                schema_dict = output_schema
            case type():
                schema_dict = _to_strict_json_schema(TypeAdapter(output_schema).json_schema())
            case _ as unreachable:
                assert_never(unreachable)
        # Handle sandbox_policy - convert string to dict if needed
        match sandbox_policy:
            case None:
                policy: SandboxPolicy | None = None
            case str():
                dct = {"type": kebab_to_camel(sandbox_policy)}
                policy = TypeAdapter[SandboxPolicy](SandboxPolicy).validate_python(dct)
            case (
                DangerFullAccessSandboxPolicy()
                | ReadOnlySandboxPolicy()
                | ExternalSandboxSandboxPolicy()
                | WorkspaceWriteSandboxPolicy()
            ):
                policy = sandbox_policy
            case _:
                assert_never(sandbox_policy)
        in_: list[UserInput] = (
            [TextUserInput(text=user_input)] if isinstance(user_input, str) else list(user_input)
        )
        params = TurnStartParams(
            thread_id=self.thread_id,
            input=in_,
            model=model,
            effort=effort,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            cwd=cwd,
            sandbox_policy=policy,
            service_tier=service_tier,
            output_schema=schema_dict,
            personality=personality,
            summary=summary,
            collaboration_mode=collaboration_mode,
            responsesapi_client_metadata=responsesapi_client_metadata,
            environments=environments,
            permissions=permissions,
        )
        turn_queue: asyncio.Queue[CodexEvent | Exception | None] = asyncio.Queue()
        turn_key: str | None = None
        turn_id: str | None = None
        finished = False  # The turn ended (or the connection did): nothing to interrupt
        self._client._begin_turn_start()
        # One try: a cancellation while _end_turn_start hands out buffered events
        # still forgets the queue and interrupts the turn.
        try:
            try:
                turn_result, cancelled = await self._send_start("turn/start", params)
                response = TurnStartResponse.model_validate(turn_result)
                turn_id = response.turn.id
                turn_key = f"{self.thread_id}:{turn_id}"
            finally:
                await self._client._end_turn_start(turn_key, turn_queue)
            if cancelled is not None:
                raise cancelled
            while True:
                event = await turn_queue.get()
                match event:
                    case None:
                        finished = True
                        raise self._connection_closed()
                    case Exception() as err:
                        finished = True
                        raise err
                    case TurnCompletedEvent():
                        finished = True
                        yield event
                        break
                    # will_retry: a stream error Codex retries on its own (yielded below)
                    case ErrorMessage(params=ErrorNotification(error=error, will_retry=False)):
                        finished = True
                        yield event
                        raise TurnFailedError(error.message, turn_id=turn_id)
                    case ThreadTokenUsageUpdatedEvent(
                        params=ThreadTokenUsageUpdatedNotification(token_usage=usage)
                    ):
                        self.usage = usage
                        yield event
                    case _:
                        yield event
        finally:
            has_other_streams = (
                self._client._unregister_turn_queue(turn_key, turn_queue)
                if turn_key is not None
                else False
            )
            if turn_id is not None and not finished and not has_other_streams:
                await self._interrupt_abandoned_turn(self.thread_id, turn_id)

    async def turn_steer(
        self,
        user_input: str | Sequence[UserInput],
        *,
        expected_turn_id: str,
        responsesapi_client_metadata: dict[str, Any] | None = None,
    ) -> TurnSteerResponse:
        """Steer a running turn with additional input.

        Args:
            user_input: Additional user input
            expected_turn_id: The expected active turn ID (precondition)
            responsesapi_client_metadata: Optional turn-scoped Responses API client metadata.

        Returns:
            TurnSteerResponse with the turn ID
        """
        params = TurnSteerParams(
            thread_id=self.thread_id,
            input=[TextUserInput(text=user_input)]
            if isinstance(user_input, str)
            else list(user_input),
            expected_turn_id=expected_turn_id,
            responsesapi_client_metadata=responsesapi_client_metadata,
        )
        result = await self._client.dispatch.send_request("turn/steer", params)
        return TurnSteerResponse.model_validate(result)

    async def turn_interrupt(self, turn_id: str) -> None:
        """Interrupt a running turn.

        An empty ``turn_id`` interrupts whatever runs on the thread. A review needs that:
        the turn named by its response and events runs under another ID.
        """
        params = TurnInterruptParams(thread_id=self.thread_id, turn_id=turn_id)
        await self._client.dispatch.send_request("turn/interrupt", params)

    async def _send_start(
        self, method: str, params: TurnStartParams | ReviewStartParams
    ) -> tuple[Any, asyncio.CancelledError | None]:
        """Send a request that starts a turn.

        If the caller is cancelled meanwhile, Codex runs the turn all the same, and only the
        response has the ID to interrupt it: wait for it (bounded).

        Returns:
            The result, and the cancellation the caller has to raise after its cleanup
        """
        request = asyncio.create_task(self._client.dispatch.send_request(method, params))
        try:
            return await asyncio.shield(request), None
        except asyncio.CancelledError as cancelled:
            try:
                async with asyncio.timeout(ABANDONED_TURN_INTERRUPT_TIMEOUT):
                    return await request, cancelled
            except Exception as exc:  # noqa: BLE001
                logger.debug("%s failed after it was cancelled: %s", method, exc)
                raise cancelled from None

    async def _interrupt_abandoned_turn(self, thread_id: str, turn_id: str) -> None:
        """Stop a turn whose stream was cancelled or closed early (best effort, bounded)."""
        params = TurnInterruptParams(thread_id=thread_id, turn_id=turn_id)
        try:
            async with asyncio.timeout(ABANDONED_TURN_INTERRUPT_TIMEOUT):
                await self._client.dispatch.send_request("turn/interrupt", params)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Interrupting abandoned turn %s failed: %s", turn_id, exc)

    async def turn_stream_structured[ResultType: BaseModel](
        self,
        user_input: str | list[UserInput],
        result_type: type[ResultType],
        *,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        cwd: str | None = None,
        sandbox_policy: SandboxMode | SandboxPolicy | None = None,
        personality: Personality | None = None,
        service_tier: str | None = None,
        summary: ReasoningSummary | None = None,
        collaboration_mode: CollaborationMode | None = None,
    ) -> ResultType:
        """Start a turn with structured output and return the parsed result.

        Args:
            user_input: User input as string or list of items
            result_type: Pydantic model class for the expected result
            model: Optional model override for this turn
            effort: Optional reasoning effort override
            approval_policy: Optional approval policy
            approvals_reviewer: Where approval requests are routed for review
            cwd: Optional working directory override
            sandbox_policy: Optional sandbox mode or policy dict
            personality: Optional personality override
            service_tier: Optional service tier (fast/flex)
            summary: Optional reasoning summary mode
            collaboration_mode: Optional collaboration mode preset (experimental)

        Returns:
            Parsed Pydantic model instance of type result_type
        """
        turn: Turn | None = None
        async for event in self.turn_stream(
            user_input,
            model=model,
            effort=effort,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            cwd=cwd,
            sandbox_policy=sandbox_policy,
            output_schema=result_type,
            personality=personality,
            service_tier=service_tier,
            summary=summary,
            collaboration_mode=collaboration_mode,
        ):
            match event:
                case TurnCompletedEvent(params=TurnCompletedData(turn=t)):
                    turn = t
                case ErrorMessage(
                    params=ErrorNotification(error=error, turn_id=turn_id, will_retry=False)
                ):
                    raise TurnFailedError(error.message, turn_id=turn_id)

        if turn is None:
            raise CodexRequestError(code=-1, message="Turn completed without a TurnCompletedEvent")
        if turn.status != "completed":
            detail = turn.error.message if turn.error is not None else f"Turn {turn.status}"
            raise TurnFailedError(detail, turn_id=turn.id)
        response_text = turn.final_response
        if response_text is None:
            raise CodexRequestError(code=-1, message="Turn completed without a final response")
        return result_type.model_validate_json(response_text)

    # -- Thread operations ---------------------------------------------------

    async def read(self, *, include_turns: bool = False) -> ThreadReadResponse:
        """Read thread data (see `CodexClient.thread_read`)."""
        return await self._client.thread_read(self.thread_id, include_turns=include_turns)

    async def unsubscribe(self) -> ThreadUnsubscribeResponse:
        """Stop listening to this thread's events."""
        params = ThreadUnsubscribeParams(thread_id=self.thread_id)
        result = await self._client.dispatch.send_request("thread/unsubscribe", params)
        self._client._active_threads.discard(self.thread_id)
        return ThreadUnsubscribeResponse.model_validate(result)

    async def archive(self) -> None:
        """Archive this thread."""
        params = ThreadArchiveParams(thread_id=self.thread_id)
        await self._client.dispatch.send_request("thread/archive", params)
        self._client._active_threads.discard(self.thread_id)

    async def delete(self, *, saved_side_chat_ids: list[str] | None = None) -> None:
        """Permanently delete this thread; see `CodexClient.thread_delete`.

        Args:
            saved_side_chat_ids: Saved side chats of this thread to delete with it
                (experimental upstream)
        """
        await self._client.thread_delete(self.thread_id, saved_side_chat_ids=saved_side_chat_ids)

    async def unarchive(self) -> ThreadUnarchiveResponse:
        """Unarchive this thread."""
        params = ThreadUnarchiveParams(thread_id=self.thread_id)
        result = await self._client.dispatch.send_request("thread/unarchive", params)
        return ThreadUnarchiveResponse.model_validate(result)

    async def set_name(self, name: str) -> None:
        """Set a user-facing name for this thread."""
        params = ThreadSetNameParams(thread_id=self.thread_id, name=name)
        await self._client.dispatch.send_request("thread/name/set", params)

    async def compact_start(self) -> None:
        """Trigger context compaction for this thread."""
        params = ThreadCompactStartParams(thread_id=self.thread_id)
        await self._client.dispatch.send_request("thread/compact/start", params)

    def realtime(
        self,
        output_modality: RealtimeOutputModality,
        prompt: str | None = None,
        *,
        realtime_session_id: str | None = None,
        transport: ThreadRealtimeStartTransport | None = None,
        start_timeout: float | None = DEFAULT_START_TIMEOUT,
        **options: Unpack[RealtimeStartOptions],
    ) -> RealtimeSession:
        """Open a realtime voice session on this thread.

        Returns an async context manager that sends ``thread/realtime/start``
        on enter and ``thread/realtime/stop`` on exit.  Iterate over the
        returned object to receive realtime events.

        Only the options you pass are sent; the app-server's configured
        defaults apply to the rest (its default transport is a websocket).

        Args:
            output_modality: ``"audio"`` or ``"text"`` (text needs realtime ``v2``).
            prompt: Instructions for the realtime model.
            realtime_session_id: Resume / name a realtime session.
            transport: ``WebrtcThreadRealtimeStartTransport(sdp=offer)`` for a WebRTC
                peer (a browser or ``aiortc``), ``ExistingCallThreadRealtimeStartTransport``
                for a call the client already created, or the websocket default.
            start_timeout: Seconds to wait for the session (and SDP answer) to start;
                ``None`` waits forever.
            **options: Further ``thread/realtime/start`` settings, see
                :class:`~codexed.client.realtime.RealtimeStartOptions`.

        Example::

            async with session.realtime("audio", prompt="You are helpful") as rt:
                await rt.send_text("hello")
                async for event in rt:
                    ...

            # WebRTC: the peer sends audio to OpenAI directly, Codex only signals
            transport = WebrtcThreadRealtimeStartTransport(sdp=offer)
            async with session.realtime("audio", transport=transport, version="v3") as rt:
                await peer.set_remote_description(rt.sdp_answer)
        """
        return RealtimeSession(
            self._client,
            self.thread_id,
            output_modality=output_modality,
            prompt=prompt,
            realtime_session_id=realtime_session_id,
            transport=transport,
            start_timeout=start_timeout,
            **options,
        )

    async def realtime_list(
        self,
        *,
        session_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        order: ThreadRealtimeOrder | None = None,
        after_position: int | None = None,
        from_observed_at_ms: int | None = None,
        to_observed_at_ms: int | None = None,
        event_id: str | None = None,
        required_through_position: int | None = None,
        snapshot_end: int | None = None,
    ) -> ThreadRealtimeListResponse:
        """List this thread's realtime timeline items (``thread/realtime/list``).

        Args:
            session_id: Only items of this realtime session.
            cursor: Pagination cursor from a previous response's ``next_cursor``.
            limit: Maximum number of items.
            order: ``"observedAt"`` (default) or ``"position"``.
            after_position: Only items after this committed position.
            from_observed_at_ms: Inclusive observation-time lower bound.
            to_observed_at_ms: Exclusive observation-time upper bound.
            event_id: Wait until this exact event id is projected.
            required_through_position: Wait until the projection includes this position.
            snapshot_end: Exclusive committed position delimiting an immutable snapshot.
        """
        params = ThreadRealtimeListParams(
            thread_id=self.thread_id,
            session_id=session_id,
            cursor=cursor,
            limit=limit,
            order=order,
            after_position=after_position,
            from_observed_at_ms=from_observed_at_ms,
            to_observed_at_ms=to_observed_at_ms,
            event_id=event_id,
            required_through_position=required_through_position,
            snapshot_end=snapshot_end,
        )
        result = await self._client.dispatch.send_request("thread/realtime/list", params)
        return ThreadRealtimeListResponse.model_validate(result)

    async def list_turns(
        self,
        cursor: str | None = None,
        limit: int | None = None,
        sort_direction: SortDirection | None = None,
        *,
        items_view: TurnItemsView | None = None,
    ) -> ThreadTurnsListResponse:
        """A page of this thread's turns (see `CodexClient.thread_turns_list`).

        ``items_view="full"`` returns every item of each turn; the server's default is a
        summary.
        """
        return await self._client.thread_turns_list(
            self.thread_id,
            cursor=cursor,
            limit=limit,
            items_view=items_view,
            sort_direction=sort_direction,
        )

    async def revert(self, before_turn_id: str) -> ThreadRevertResponse:
        """Replace the thread's persisted history with the turns before `before_turn_id`.

        The given turn and all later turns are dropped. Only conversation history
        changes; local file changes are not reverted.

        Args:
            before_turn_id: First turn to drop (it and every later turn are removed)

        Returns:
            Updated thread metadata and cursors for re-hydrating the retained history
        """
        params = ThreadRevertParams(thread_id=self.thread_id, before_turn_id=before_turn_id)
        result = await self._client.dispatch.send_request("thread/revert", params)
        return ThreadRevertResponse.model_validate(result)

    async def shell_command(self, command: str) -> None:
        """Run a user-initiated shell command against this thread.

        Executes the command unsandboxed, as if the user typed ``!command``
        in the Codex CLI.

        Args:
            command: Shell command to execute.
        """
        params = ThreadShellCommandParams(thread_id=self.thread_id, command=command)
        await self._client.dispatch.send_request("thread/shellCommand", params)

    # -- Review --------------------------------------------------------------

    async def review_start(
        self,
        target: ReviewTarget,
        *,
        delivery: ReviewDelivery = "inline",
    ) -> ReviewStartResponse:
        """Start a code review.

        Inline delivery runs the review on the same thread, so review items
        appear in the existing thread history.  Detached delivery creates a new
        thread for the review, keeping the original thread's history clean.

        Args:
            target: Review target (uncommittedChanges, baseBranch, commit, or custom)
            delivery: Where to run the review (inline or detached)

        Returns:
            ReviewStartResponse with turn and review thread ID
        """
        params = ReviewStartParams(thread_id=self.thread_id, target=target, delivery=delivery)
        result = await self._client.dispatch.send_request("review/start", params)
        return ReviewStartResponse.model_validate(result)

    async def review_stream(
        self,
        target: ReviewTarget,
        *,
        delivery: ReviewDelivery = "inline",
    ) -> AsyncIterator[CodexEvent]:
        """Start a code review and stream events.

        Inline delivery runs the review on the same thread, so review items
        appear in the existing thread history.  Detached delivery creates a new
        thread for the review, keeping the original thread's history clean.

        Args:
            target: Review target (uncommittedChanges, baseBranch, commit, or custom)
            delivery: Where to run the review (inline or detached)

        Yields:
            CodexEvent: Streaming events from the review turn

        Cancelling the consumer, or closing the stream before the turn completes,
        interrupts the review turn.
        """
        params = ReviewStartParams(thread_id=self.thread_id, target=target, delivery=delivery)
        turn_queue: asyncio.Queue[CodexEvent | Exception | None] = asyncio.Queue()
        turn_key: str | None = None
        turn_id: str | None = None
        review_thread_id = self.thread_id
        finished = False  # The turn ended (or the connection did): nothing to interrupt
        self._client._begin_turn_start()
        try:  # One try, as in turn_stream
            try:
                result, cancelled = await self._send_start("review/start", params)
                response = ReviewStartResponse.model_validate(result)
                turn_id = response.turn.id
                review_thread_id = response.review_thread_id
                turn_key = f"{review_thread_id}:{turn_id}"
            finally:
                await self._client._end_turn_start(turn_key, turn_queue)
            if cancelled is not None:
                raise cancelled
            while True:
                event = await turn_queue.get()
                match event:
                    case None:
                        finished = True
                        raise self._connection_closed()
                    case Exception() as err:
                        finished = True
                        raise err
                    case TurnCompletedEvent():
                        finished = True
                        yield event
                        break
                    # will_retry: a stream error Codex retries on its own (yielded below)
                    case ErrorMessage(params=ErrorNotification(error=error, will_retry=False)):
                        finished = True
                        yield event
                        raise TurnFailedError(error.message, turn_id=turn_id)
                    case _:
                        yield event
        finally:
            has_other_streams = (
                self._client._unregister_turn_queue(turn_key, turn_queue)
                if turn_key is not None
                else False
            )
            if turn_id is not None and not finished and not has_other_streams:
                # Whatever runs there: the review's turn runs under another ID than its own
                await self._interrupt_abandoned_turn(review_thread_id, "")

    # -- Fork ----------------------------------------------------------------

    async def fork(
        self,
        *,
        path: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        model_provider: str | None = None,
        base_instructions: str | None = None,
        developer_instructions: str | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        sandbox: SandboxMode | None = None,
        config: dict[str, Any] | None = None,
        tools: list[ToolConfig] | None = None,
        code_mode: bool | None = None,
        service_tier: str | None = None,
        ephemeral: bool | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        last_turn_id: str | None = None,
        before_turn_id: str | None = None,
        exclude_turns: bool | None = None,
        permissions: str | None = None,
        attach_to_source: bool | None = None,
        thread_source: ThreadSource | None = None,
        use_search_mcp: bool | None = None,
    ) -> Session:
        """Fork this thread into a new thread with copied history.

        Args:
            path: Path to thread storage
            cwd: Working directory for the forked thread
            model: Model override for forked thread
            model_provider: Model provider override
            base_instructions: Base system instructions for forked thread
            developer_instructions: Developer instructions for forked thread
            approval_policy: Tool approval policy for forked thread
            approvals_reviewer: Where approval requests are routed for review
            sandbox: Sandbox mode for forked thread
            config: Additional configuration overrides
            tools: The builtin tools the model may use, see `CodexClient.thread_start`.
                ``None`` uses server defaults, not the tools of this thread.
            code_mode: Enable experimental code mode feature flag
            service_tier: Service tier
            ephemeral: If true, forked thread is not persisted
            mcp_servers: Per-thread MCP server configurations
            last_turn_id: Fork through this turn (inclusive), omitting later turns
            before_turn_id: Fork before this turn, excluding it and all later turns
            exclude_turns: When true, return only thread metadata and live fork state
                            without populating `thread.turns`. This is useful when
                            the client plans to call `thread/turns/list` immediately after forking.
            permissions: Named permissions profile ID (cannot be combined with sandbox)
            attach_to_source: Persist the fork as an attached thread of this one (e.g. a
                side chat), hidden from ordinary listings; see `CodexClient.thread_fork`.
                Experimental upstream.
            thread_source: Client-supplied source classification of the fork (the Codex TUI
                uses `"tui_side_chat"` for its side chats)
            use_search_mcp: Web search through MCP (True) or the native web search (False);
                omitted keeps the server's routing. Experimental upstream.

        Returns:
            Session wrapping the new forked thread
        """
        return await self._client.thread_fork(
            self.thread_id,
            path=path,
            cwd=cwd,
            model=model,
            model_provider=model_provider,
            base_instructions=base_instructions,
            developer_instructions=developer_instructions,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            sandbox=sandbox,
            config=config,
            tools=tools,
            code_mode=code_mode,
            service_tier=service_tier,
            ephemeral=ephemeral,
            mcp_servers=mcp_servers,
            last_turn_id=last_turn_id,
            before_turn_id=before_turn_id,
            exclude_turns=exclude_turns,
            permissions=permissions,
            attach_to_source=attach_to_source,
            thread_source=thread_source,
            use_search_mcp=use_search_mcp,
        )

    async def read_resource(self, server: str, uri: str) -> list[ResourceContents]:
        """Read a resource from the MCP server."""
        params = McpResourceReadParams(server=server, thread_id=self.thread_id, uri=uri)
        result = await self._client.dispatch.send_request("mcpServer/resource/read", params)
        data = McpResourceReadResponse.model_validate(result)
        ta = TypeAdapter[ResourceContents](ResourceContents)

        return [ta.validate_python(i.model_dump(by_alias=True)) for i in data.contents]

    async def tool_call(
        self,
        server: str,
        tool: str,
        arguments: Any | None = None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Call a tool on the MCP server."""
        params = McpServerToolCallParams(
            server=server,
            thread_id=self.thread_id,
            tool=tool,
            arguments=arguments,
            meta=meta,
        )
        result = await self._client.dispatch.send_request("mcpServer/tool/call", params)
        data = McpServerToolCallResponse.model_validate(result)
        return CallToolResult(
            structured_content=data.structured_content,
            is_error=bool(data.is_error),
            content=data.content,
            meta=data.meta,
        )

    def _connection_closed(self) -> TransportClosedError:
        """The error for a stream whose connection ended before the turn completed."""
        reason = self._client.dispatch.closed_error or "connection closed"
        return TransportClosedError(f"Codex app-server connection ended mid-turn: {reason}")

    def __repr__(self) -> str:
        return f"Session(thread_id={self.thread_id!r})"

    async def inject_items(self, items: list[ResponseItem]) -> None:
        """Inject raw responses-API Items into the thread's model-visible history."""
        params = ThreadInjectItemsParams(items=items, thread_id=self.thread_id)
        await self._client.dispatch.send_request("thread/inject_items", params)

    async def set_memory_mode(self, mode: ThreadMemoryMode) -> None:
        """Set the thread's memory mode."""
        params = ThreadMemoryModeSetParams(mode=mode, thread_id=self.thread_id)
        await self._client.dispatch.send_request("thread/memoryMode/set", params)

    async def attach_environment(self, environment_id: str, cwd: str, *, turn_id: str) -> None:
        """Attach a prepared execution environment to this thread (experimental upstream).

        Adds the environment to the thread during the given active turn. Upstream allows
        this only for a stdio-hosted app-server and a turn that is still running. The
        server then reports the connection with `thread/environment/connected` /
        `thread/environment/disconnected` events.

        Args:
            environment_id: ID of the prepared environment
            cwd: Working directory inside the environment
            turn_id: The thread's active turn
        """
        params = ThreadEnvironmentAttachParams(
            environment_id=environment_id, cwd=cwd, thread_id=self.thread_id, turn_id=turn_id
        )
        await self._client.dispatch.send_request("thread/environment/attach", params)

    async def sample(
        self,
        prompt: str,
        *,
        expected_turn_id: str,
        allow_in_progress_turn: bool | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        stream: bool | None = None,
        interrupt_on_cancel: bool | None = None,
        disable_mcp: bool | None = None,
        thread_source: ThreadSource | None = None,
        turn_trigger: str | None = None,
        responsesapi_client_metadata: dict[str, Any] | None = None,
    ) -> ThreadSampleResponse:
        """Sample one model response from the thread's context without starting a turn.

        Experimental upstream. `prompt` is answered against the history up to
        `expected_turn_id`; no turn is started and no turn events are streamed.

        Args:
            prompt: The prompt to sample a response for
            expected_turn_id: The thread's latest turn (precondition); it must be finished
                (completed, failed or interrupted) unless `allow_in_progress_turn` is set
            allow_in_progress_turn: Allow sampling while the latest turn is still running
            model: Model override (default: the thread's model)
            effort: Reasoning effort, applied only where the provider and model support
                cache-preserving effort updates
            stream: Send provisional text as `thread/sample/textDelta` events before the
                response (they reach `client.add_event_listener` listeners, keyed by the
                JSON-RPC request id)
            interrupt_on_cancel: Override whether cancelling the sample interrupts the
                upstream request (default: inherited from the thread). Cancelling the
                call (e.g. the task awaiting it) sends ``thread/sample/cancel``.
            disable_mcp: Disable MCP servers (for incremental tools on Responses Lite)
            thread_source: Source label for the sample
            turn_trigger: What triggered the sample
            responsesapi_client_metadata: Extra metadata for Codex's Responses API turn metadata

        Returns:
            The response: `text` (None if the model attempted a tool call or gave no text),
            `response_id`, `source_turn_id` and token counts.
        """
        params = ThreadSampleParams(
            thread_id=self.thread_id,
            prompt=prompt,
            expected_turn_id=expected_turn_id,
            allow_in_progress_turn=allow_in_progress_turn,
            model=model,
            effort=effort,
            stream=stream,
            interrupt_on_cancel=interrupt_on_cancel,
            disable_mcp=disable_mcp,
            thread_source=thread_source,
            turn_trigger=turn_trigger,
            responsesapi_client_metadata=responsesapi_client_metadata,
        )
        sent_ids: list[int | str] = []
        try:
            result = await self._client.dispatch.send_request(
                "thread/sample", params, on_sent=sent_ids.append
            )
        except asyncio.CancelledError:
            if sent_ids:  # The server samples on unless told: stop it (bounded)
                await self._cancel_abandoned_sample(sent_ids[0])
            raise
        return ThreadSampleResponse.model_validate(result)

    async def _cancel_abandoned_sample(self, request_id: int | str) -> None:
        """Cancel a ``thread/sample`` request whose caller was cancelled (best effort)."""
        params = ThreadSampleCancelParams(request_id=request_id)
        try:
            async with asyncio.timeout(ABANDONED_TURN_INTERRUPT_TIMEOUT):
                await self._client.dispatch.send_request("thread/sample/cancel", params)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Cancelling abandoned sample %s failed: %s", request_id, exc)

    @deprecated(
        "Session.warning() is deprecated: `warning` is a server->client notification, "
        "current app-servers reject it as a request. It will be removed in the next minor release."
    )
    async def warning(self, message: str) -> None:
        """Send a thread-related warning message to the app-server (deprecated)."""
        params = WarningNotification(message=message, thread_id=self.thread_id)
        await self._client.dispatch.send_request("warning", params)

    @deprecated(
        "Session.guardian_warning() is deprecated: guardian warnings are server->client "
        "notifications, current app-servers reject them as a request. It will be removed in the "
        "next minor release."
    )
    async def guardian_warning(self, message: str) -> None:
        """Send a thread-related guardian warning to the app-server (deprecated)."""
        params = GuardianWarningNotification(message=message, thread_id=self.thread_id)
        await self._client.dispatch.send_request("warning", params)

    async def guardian_review(
        self,
        tool_call: FunctionCallResponseItem | CustomToolCallResponseItem,
        *,
        root_evidence: GuardianRootEvidence | None = None,
    ) -> ThreadGuardianReviewResponse:
        """Ask the Guardian reviewer whether a tool call would be allowed (experimental upstream).

        Assesses `tool_call` against this thread's history, policy, tool catalog and
        environment without appending or executing it; the thread must be idle. The verdict
        grants no permission to run the call. The connection stays subscribed to the thread
        afterwards, and sequential reviews on the same loaded thread can reuse the reviewer's
        history (it keeps a conversation separate from the actor's).

        Typical use: review a recorded worker's action. Start a thread, inject the worker's
        history with `inject_items`, then call this with the pending call. With
        `features.guardianv3.enabled` (set at app-server startup) use a persisted thread
        (`ephemeral=False`, paginated history); V3 waits for injected history to be processed
        and rejects `root_evidence`. Without V3 (transcript reviewer), use an ephemeral thread
        and pass the parent conversation as `root_evidence` on every review: changing or
        omitting it invalidates the reviewer's history. Parent messages never enter the
        worker history.

        Args:
            tool_call: A plaintext Responses API `function_call` or `custom_tool_call`
            root_evidence: Bounded parent messages (in recorded order, role `user` or
                `assistant`) plus flags telling whether user instructions / assistant
                context were left out of them

        Returns:
            The assessment (`outcome` allow/deny, `rationale`, `risk_level`,
            `user_authorization`), the reviewed `call_id` and `used_root_evidence`. Check
            `used_root_evidence` and `call_id` before relying on a root-evidence review:
            older servers ignore the evidence and review only the thread history.
        """
        params = ThreadGuardianReviewParams(
            thread_id=self.thread_id, tool_call=tool_call, root_evidence=root_evidence
        )
        result = await self._client.dispatch.send_request("thread/guardianReview", params)
        return ThreadGuardianReviewResponse.model_validate(result)

    async def approve_guardian_denied_action(self, event: Any) -> None:
        """Send a request to the server to approve a guardian denied action."""
        params = ThreadApproveGuardianDeniedActionParams(event=event, thread_id=self.thread_id)
        await self._client.dispatch.send_request("thread/approveGuardianDeniedAction", params)
