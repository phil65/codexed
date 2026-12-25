"""Pydantic models for Codex JSON-RPC API requests and responses."""

import logging
from typing import Any, Self

from mcp.types import Resource, ResourceTemplate, Tool
from pydantic import Field, ValidationError, ValidatorFunctionWrapHandler, field_validator

from codexed.models.base import IS_DEV, CodexBaseModel, WireNameModel
from codexed.models.codex_types import ApprovalDecision, SkillApprovalDecision
from codexed.models.thread_item import ThreadItem, ThreadItemAgentMessage
from codexed.models.v2_protocol import (
    AbsolutePathBuf,
    GitInfo,
    McpAuthStatus,
    McpServerConnectionStatus,
    McpServerInfo,
    NetworkApprovalProtocol,
    NetworkDomainPermission,
    ReasoningEffort,
    SessionSource,
    ThreadEnvironment,
    ThreadExtra,
    ThreadHistoryMode,
    ThreadSection,
    ThreadStatus,
    ThreadTurnMetadataPage,
    TurnError,
    TurnItemsView,
    TurnStatus,
)


logger = logging.getLogger(__name__)


def _validate_turn_items(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Skip individual unparseable turn items outside strict mode so thread history stays usable."""
    if IS_DEV or not isinstance(value, list):
        return handler(value)
    valid: list[ThreadItem] = []
    for index, item in enumerate(value):
        try:
            valid.extend(handler([item]))
        except ValidationError as exc:
            item_type = item.get("type") if isinstance(item, dict) else type(item).__name__
            first = exc.errors(include_url=False)[0]
            logger.warning(
                "Skipping invalid turn item %d (type=%r) that does not match codexed models: %s",
                index,
                item_type,
                first["msg"],
            )
    return valid


class NetworkApprovalContext(CodexBaseModel):
    """Network approval context for command approvals."""

    host: str
    protocol: NetworkApprovalProtocol


class NetworkPolicyAmendment(CodexBaseModel):
    """Proposed network policy amendment."""

    host: str
    action: NetworkDomainPermission


type ExecPolicyAmendment = list[str]
"""Proposed execpolicy amendment: the command prefix that then runs without asking."""


class _ExecpolicyAmendmentBody(WireNameModel):
    execpolicy_amendment: ExecPolicyAmendment


class AcceptWithExecpolicyAmendment(CodexBaseModel):
    """Approve a command, and from now on every command with the same prefix."""

    accept_with_execpolicy_amendment: _ExecpolicyAmendmentBody

    @classmethod
    def of(cls, amendment: ExecPolicyAmendment) -> Self:
        """The decision for ``amendment`` (the request's ``proposed_execpolicy_amendment``)."""
        body = _ExecpolicyAmendmentBody(execpolicy_amendment=amendment)
        return cls(accept_with_execpolicy_amendment=body)

    @property
    def amendment(self) -> ExecPolicyAmendment:
        """The command prefix that then runs without asking."""
        return self.accept_with_execpolicy_amendment.execpolicy_amendment


class _NetworkPolicyAmendmentBody(WireNameModel):
    network_policy_amendment: NetworkPolicyAmendment


class ApplyNetworkPolicyAmendment(CodexBaseModel):
    """Allow or deny a host from now on (the rule's ``action``)."""

    apply_network_policy_amendment: _NetworkPolicyAmendmentBody

    @classmethod
    def of(cls, amendment: NetworkPolicyAmendment) -> Self:
        """The decision for one of the request's ``proposed_network_policy_amendments``."""
        body = _NetworkPolicyAmendmentBody(network_policy_amendment=amendment)
        return cls(apply_network_policy_amendment=body)

    @property
    def amendment(self) -> NetworkPolicyAmendment:
        """The rule for the host."""
        return self.apply_network_policy_amendment.network_policy_amendment


type CommandApprovalDecision = (
    ApprovalDecision | AcceptWithExecpolicyAmendment | ApplyNetworkPolicyAmendment
)
"""Answer to a command approval request."""


class ToolRequestUserInputOption(CodexBaseModel):
    """A selectable option for a user input question."""

    label: str
    description: str


class ToolRequestUserInputQuestion(CodexBaseModel):
    """A question in a tool request for user input."""

    id: str
    header: str
    question: str
    is_other: bool = False
    is_secret: bool = False
    options: list[ToolRequestUserInputOption] | None = None

    def to_schema_property(self) -> dict[str, Any]:
        """Convert a Codex user input question to a JSON Schema property.

        Maps question options to enum values, and handles secret/free-text questions.

        Returns:
            JSON Schema property definition
        """
        prop: dict[str, Any] = {"title": self.header or self.id}
        if self.question:
            prop["description"] = self.question

        if self.options and not self.is_other:
            # Question with fixed options -> enum
            prop["type"] = "string"
            prop["enum"] = [opt.label for opt in self.options]
        elif self.options and self.is_other:
            # Options with an "other" free-text fallback -> enum + freeform
            prop["type"] = "string"
            prop["enum"] = [opt.label for opt in self.options]
        else:
            # Free-text question
            prop["type"] = "string"

        if self.is_secret:
            prop["writeOnly"] = True

        return prop


class ToolRequestUserInputAnswer(CodexBaseModel):
    """A user's answer to a request_user_input question."""

    answers: list[str]


class SkillRequestApprovalResponse(CodexBaseModel):
    """Response for skill/requestApproval server request.

    Deprecated: upstream removed the request; removed in the next minor release.
    """

    decision: SkillApprovalDecision


class Turn(CodexBaseModel):
    """Turn data structure."""

    id: str

    client_turn_id: str | None = None
    """
    Opaque identifier supplied by the caller when starting this turn, if any.
    """
    metadata: ThreadTurnMetadataPage | None = None
    """
    First page of saved metadata of a summary turn from `thread/turns/list` (experimental
    upstream; null when unavailable). Continue with `CodexClient.thread_metadata_list`.
    """
    completed_at: int | None = None
    """
    Unix timestamp (in seconds) when the turn completed.
    """
    duration_ms: int | None = None
    """
    Duration between turn start and completion in milliseconds, if known.
    """
    error: TurnError | None = None
    """
    Only populated when the Turn's status is failed.
    """
    items: list[ThreadItem]
    """
    Only populated on a `thread/resume` or `thread/fork` response.

    For all other responses and notifications returning a Turn,
    the items field will be an empty list.
    """
    started_at: int | None = None
    """
    Unix timestamp (in seconds) when the turn started.
    """
    status: TurnStatus

    @property
    def final_response(self) -> str | None:
        """Extract the final assistant response text from this turn.

        Looks for the last ``ThreadItemAgentMessage`` with ``phase="final_answer"``.
        Falls back to the last agent message with no phase (for models that don't
        emit phase metadata). Returns None if the turn has no agent messages.

        For structured output turns, this returns the raw JSON string.
        """
        last_unphased: str | None = None
        for item in reversed(self.items):
            match item:
                case ThreadItemAgentMessage(phase="final_answer", text=text):
                    return text
                case ThreadItemAgentMessage(phase=None, text=text) if last_unphased is None:
                    last_unphased = text
        return last_unphased

    items_view: TurnItemsView | None = None
    """How completely the turn's items are included in this payload."""
    root_turn_id: str | None = None

    @field_validator("items", mode="wrap")
    @classmethod
    def _skip_invalid_items(cls, value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        return _validate_turn_items(value, handler)


class TurnsPage(CodexBaseModel):
    """A page of turns."""

    backwards_cursor: str | None = None
    data: list[Turn]
    next_cursor: str | None = None


class Thread(CodexBaseModel):
    agent_nickname: str | None = None
    """
    Optional random unique nickname assigned to an AgentControl-spawned sub-agent.
    """
    agent_role: str | None = None
    """
    Optional role (agent_role) assigned to an AgentControl-spawned sub-agent.
    """
    cli_version: str
    """
    Version of the CLI that created the thread.
    """
    created_at: int
    """
    Unix timestamp (in seconds) when the thread was created.
    """
    cwd: AbsolutePathBuf
    """
    Working directory captured for the thread.
    """
    ephemeral: bool
    """
    Whether the thread is ephemeral and should not be materialized on disk.
    """
    forked_from_id: str | None = None
    """
    Source thread id when this thread was created by forking another thread.
    """
    git_info: GitInfo | None = None
    """
    Optional Git metadata captured when the thread was created.
    """
    id: str
    model_provider: str
    """
    Model provider used for this thread (for example, 'openai').
    """
    name: str | None = None
    """
    Optional user-facing thread title.
    """
    path: str | None = None
    """
    [UNSTABLE] Path to the thread on disk.
    """
    preview: str
    """
    Usually the first user message in the thread, if available.
    """
    source: SessionSource
    """
    Origin of the thread (CLI, VSCode, codex exec, codex app-server, etc.).
    """
    status: ThreadStatus
    """
    Current runtime status for the thread.
    """
    turns: list[Turn]
    """
    Only populated on `thread/resume`, `thread/fork`, and `thread/read`
    (when `includeTurns` is true) responses.
    For all other responses and notifications returning a Thread,
    the turns field will be an empty list.
    """
    updated_at: int
    """
    Unix timestamp (in seconds) when the thread was last updated.
    """
    attached_to_thread_id: str | None = None
    can_accept_direct_input: bool | None = None
    daybreak_enabled: bool | None = None
    daybreak_program_propagation_enrolled: bool | None = None
    environments: list[ThreadEnvironment] | None = None
    extra: ThreadExtra | None = None
    history_mode: ThreadHistoryMode | None = None
    model: str | None = None
    originator: str | None = None
    parent_thread_id: str | None = None
    project_id: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    recency_at: int | None = None
    """Unix timestamp (in seconds) used to order threads by recency."""
    section: ThreadSection | None = None
    section_entered_at: int | None = None
    session_id: str | None = None
    thread_source: str | None = None


class TurnData(CodexBaseModel):
    """Turn data in responses."""

    id: str
    client_turn_id: str | None = None
    status: TurnStatus  # always provided by the server
    thread_id: str | None = None
    items: list[ThreadItem] = Field(default_factory=list)
    error: TurnError | str | None = None
    items_view: TurnItemsView | None = None
    """How completely the turn's items are included in this payload."""
    root_turn_id: str | None = None
    started_at: int | None = None
    completed_at: int | None = None
    duration_ms: int | None = None

    @field_validator("items", mode="wrap")
    @classmethod
    def _skip_invalid_items(cls, value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        return _validate_turn_items(value, handler)


class McpServerStatusEntry(CodexBaseModel):
    """Status of a single MCP server."""

    name: str
    tools: dict[str, Tool] = Field(default_factory=dict)
    resources: list[Resource] = Field(default_factory=list)
    resource_templates: list[ResourceTemplate] = Field(default_factory=list)
    auth_status: McpAuthStatus = "unsupported"
    environment_id: str | None = None
    http_origin: str | None = None
    http_url: str | None = None
    plugin_id: str | None = None
    runtime_status: McpServerConnectionStatus | None = None
    server_capabilities: Any = None
    server_info: McpServerInfo | None = None
    tool_list_meta: Any = None
    tools_error: str | None = None
