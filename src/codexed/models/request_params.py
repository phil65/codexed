from typing import TYPE_CHECKING, Annotated, Any, Literal, Required, TypedDict

from pydantic import (
    ConfigDict,
    Discriminator,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from codexed.models.base import IS_DEV, CodexBaseModel
from codexed.models.misc import (
    CommandApprovalDecision,
    ExecPolicyAmendment,
    NetworkApprovalContext,
    NetworkPolicyAmendment,
    ToolRequestUserInputQuestion,
)
from codexed.models.v2_protocol import (
    CommandAction,
    ConfigBatchWriteParams as _ConfigBatchWriteParams,
    ConfigValueWriteParams as _ConfigValueWriteParams,
    RequestPermissionProfile,
)


if TYPE_CHECKING:
    from mcp.types import ElicitRequestFormParams, ElicitRequestURLParams, RequestParamsMeta


HazelnutScope = Literal["example", "workspace-shared", "all-shared", "personal"]
CommandApprovalKind = Literal["command", "humanCommand", "writeStdin"]
"""What a command approval is for: a command, a managed checkpoint that needs a human (only
``accept``, ``decline``, ``cancel``), or input to a running terminal."""
ProductSurface = Literal["chatgpt", "codex", "api", "atlas"]
PersistOption = Literal["session", "always"]
ChatgptAuthTokensRefreshReason = Literal["unauthorized"]


class SkillsRemoteListParams(CodexBaseModel):
    """Parameters for skills/remote/list request.

    Deprecated: upstream removed the endpoint; removed in the next minor release.
    """

    hazelnut_scope: HazelnutScope = "example"
    product_surface: ProductSurface = "codex"
    enabled: bool = False


class SkillsRemoteExportParams(CodexBaseModel):
    """Parameters for skills/remote/export request.

    Deprecated: upstream removed the endpoint; removed in the next minor release.
    """

    hazelnut_id: str


# ============================================================================
# Config params
# ============================================================================


class ConfigValueWriteParams(_ConfigValueWriteParams):
    """Parameters for config/value/write request.

    The required ``value`` may be null (it removes the key): sent also with ``exclude_none``.
    """

    @model_serializer(mode="wrap")
    def _keep_null(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        return data if self.value is not None else {**data, "value": None}


class ConfigBatchWriteParams(_ConfigBatchWriteParams):
    """Parameters for config/batchWrite request (null values as in ConfigValueWriteParams)."""

    @model_serializer(mode="wrap")
    def _keep_null(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for edit, dumped in zip(self.edits, data["edits"]):
            if edit.value is None:
                dumped["value"] = None
        return data


# ============================================================================
# Filesystem params
# ============================================================================


class CommandExecutionRequestApprovalParams(CodexBaseModel):
    """Parameters for item/commandExecution/requestApproval server request."""

    kind: CommandApprovalKind | str = "command"
    thread_id: str
    turn_id: str
    item_id: str
    started_at_ms: int | None = None
    approval_id: str | None = None
    environment_id: str | None = None
    reason: str | None = None
    network_approval_context: NetworkApprovalContext | None = None
    command: str | None = None
    cwd: str | None = None
    command_actions: list[CommandAction] | None = None
    additional_permissions: dict[str, Any] | None = None
    proposed_execpolicy_amendment: ExecPolicyAmendment | None = None
    proposed_network_policy_amendments: list[NetworkPolicyAmendment] | None = None
    available_decisions: list[CommandApprovalDecision] | None = None
    """The decisions to offer, in order (without those this version doesn't know)."""

    @field_validator("available_decisions", mode="wrap")
    @classmethod
    def _known_decisions(cls, value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        """Leave out decisions of a newer Codex: the request stays answerable."""
        if not isinstance(value, list):
            return handler(value)
        known: list[CommandApprovalDecision] = []
        for decision in value:
            try:
                known.extend(handler([decision]))
            except ValidationError:
                continue
        return known


class FileChangeRequestApprovalParams(CodexBaseModel):
    """Parameters for item/fileChange/requestApproval server request."""

    thread_id: str
    turn_id: str
    item_id: str
    started_at_ms: int | None = None
    reason: str | None = None
    grant_root: str | None = None


class RequestedPermissions(RequestPermissionProfile):
    """Permissions Codex asks for.

    The schema closes this object, but a newer Codex may ask for more kinds of permissions:
    those are ignored (so never granted) instead of making the request unanswerable.
    """

    model_config = ConfigDict(extra="forbid" if IS_DEV else "ignore")


class PermissionsRequestApprovalParams(CodexBaseModel):
    """Parameters for item/permissions/requestApproval server request.

    Codex asks for permissions beyond its sandbox (paths, network). Answer with the part to
    grant (``GrantedPermissionProfile.from_request`` for all of it, an empty one for none).
    """

    thread_id: str
    turn_id: str
    item_id: str
    started_at_ms: int | None = None
    cwd: str
    environment_id: str | None = None
    reason: str | None = None
    permissions: RequestedPermissions


class ToolRequestUserInputParams(CodexBaseModel):
    """Parameters for item/tool/requestUserInput server request."""

    thread_id: str
    turn_id: str
    item_id: str
    questions: list[ToolRequestUserInputQuestion]
    is_blocking: bool = True
    """Whether Codex waits for the answer before it goes on."""
    auto_resolution_ms: int | None = None
    """Codex goes on without an answer after this time."""


class SkillRequestApprovalParams(CodexBaseModel):
    """Parameters for skill/requestApproval server request.

    Deprecated: upstream removed the request; removed in the next minor release.
    """

    item_id: str
    skill_name: str


class DynamicToolCallParams(CodexBaseModel):
    """Parameters for item/tool/call server request."""

    thread_id: str
    turn_id: str
    call_id: str
    tool: str
    namespace: str | None = None
    arguments: Any
    supported_result_format: Any | None = None
    """Optional response format the runtime serving this call supports."""


class ToolApprovalParamDisplay(TypedDict):
    """A rendered tool parameter for display."""

    name: str
    value: Any
    display_name: str


class ToolApprovalMeta(TypedDict, total=False):
    """Metadata for MCP tool approval requests."""

    codex_approval_kind: Required[Literal["mcp_tool_call"]]
    persist: PersistOption | list[PersistOption]
    tool_name: str
    tool_title: str
    tool_description: str
    tool_params: dict[str, Any]
    tool_params_display: list[ToolApprovalParamDisplay]
    source: Literal["connector"]
    connector_id: str
    connector_name: str
    connector_description: str


def _to_mcp_meta(meta: Any) -> RequestParamsMeta | None:
    """Convert elicitation metadata to an MCP request `_meta` mapping."""
    if not meta:
        return None
    from mcp.types import RequestParamsMeta

    return TypeAdapter(RequestParamsMeta).validate_python(meta)


def _from_mcp_meta(meta: RequestParamsMeta | None) -> dict[str, Any] | None:
    """Convert an MCP request `_meta` mapping to elicitation metadata (without progress token)."""
    if meta is None:
        return None
    return {key: value for key, value in meta.items() if key != "progress_token"}


class _McpElicitationBase(CodexBaseModel):
    """Common fields for MCP elicitation requests."""

    thread_id: str
    turn_id: str | None = None
    server_name: str
    environment_id: str | None = None
    meta: ToolApprovalMeta | Any | None = Field(default=None, alias="_meta")
    """Approval metadata when ``tool_call_mcp_elicitation`` is enabled; otherwise server-defined."""
    message: str


class McpElicitationFormParams(_McpElicitationBase):
    """Form-mode MCP elicitation request."""

    mode: Literal["form"] = "form"
    requested_schema: dict[str, Any]

    def to_mcp(self) -> ElicitRequestFormParams:
        from mcp.types import ElicitRequestFormParams

        return ElicitRequestFormParams(
            message=self.message,
            requested_schema=self.requested_schema,
            meta=_to_mcp_meta(self.meta),
        )

    @classmethod
    def from_mcp(
        cls,
        params: ElicitRequestFormParams,
        thread_id: str,
        server_name: str,
        turn_id: str | None = None,
    ) -> McpElicitationFormParams:
        """Create from MCP ElicitRequestFormParams."""
        return cls(
            message=params.message,
            requested_schema=dict(params.requested_schema),
            meta=_from_mcp_meta(params.meta),
            thread_id=thread_id,
            server_name=server_name,
            turn_id=turn_id,
        )


class McpElicitationUrlParams(_McpElicitationBase):
    """URL-mode MCP elicitation request (browser-based auth)."""

    mode: Literal["url"] = "url"
    url: str
    elicitation_id: str

    def to_mcp(self) -> ElicitRequestURLParams:
        from mcp.types import ElicitRequestURLParams

        return ElicitRequestURLParams(
            message=self.message,
            url=self.url,
            elicitation_id=self.elicitation_id,
            meta=_to_mcp_meta(self.meta),
        )

    @classmethod
    def from_mcp(
        cls,
        params: ElicitRequestURLParams,
        thread_id: str,
        server_name: str,
        turn_id: str | None = None,
    ) -> McpElicitationUrlParams:
        """Create from MCP ElicitRequestURLParams.

        Raises:
            ValueError: If the MCP request carries no elicitation ID, which the
                app-server protocol requires to correlate the response
        """
        if params.elicitation_id is None:
            msg = "URL elicitation request without elicitation_id cannot be forwarded"
            raise ValueError(msg)
        return cls(
            message=params.message,
            url=params.url,
            elicitation_id=params.elicitation_id,
            meta=_from_mcp_meta(params.meta),
            thread_id=thread_id,
            server_name=server_name,
            turn_id=turn_id,
        )


McpServerElicitationRequestParams = Annotated[
    McpElicitationFormParams | McpElicitationUrlParams,
    Discriminator("mode"),
]
"""Parameters for mcpServer/elicitation/request, discriminated by mode."""


class ChatgptAuthTokensRefreshParams(CodexBaseModel):
    """Parameters for account/chatgptAuthTokens/refresh server request."""

    reason: ChatgptAuthTokensRefreshReason | str
    previous_account_id: str | None = None


mcp_elicitation_adapter: TypeAdapter[McpServerElicitationRequestParams] = TypeAdapter(
    McpServerElicitationRequestParams
)
