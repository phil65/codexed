"""Codex app-server client."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import TypeAdapter

from codexed.models import (
    ChatgptAuthTokensRefreshParams,
    ChatgptAuthTokensRefreshResponse,
    CommandExecutionRequestApprovalParams,
    CommandExecutionRequestApprovalResponse,
    DynamicToolCallParams,
    DynamicToolCallResponse,
    FileChangeRequestApprovalParams,
    FileChangeRequestApprovalResponse,
    GrantedPermissionProfile,
    McpServerElicitationResponse,
    PermissionsRequestApprovalParams,
    PermissionsRequestApprovalResponse,
    SkillRequestApprovalParams,
    SkillRequestApprovalResponse,
    ToolRequestUserInputAnswer,
    ToolRequestUserInputParams,
    ToolRequestUserInputResponse,
)
from codexed.models.request_params import (
    McpElicitationFormParams,
    McpElicitationUrlParams,
    McpServerElicitationRequestParams,
    mcp_elicitation_adapter,
)


# Server request method constants
SERVER_REQUEST_COMMAND_APPROVAL = "item/commandExecution/requestApproval"
SERVER_REQUEST_FILE_CHANGE_APPROVAL = "item/fileChange/requestApproval"
SERVER_REQUEST_PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
SERVER_REQUEST_USER_INPUT = "item/tool/requestUserInput"
SERVER_REQUEST_DYNAMIC_TOOL_CALL = "item/tool/call"
SERVER_REQUEST_SKILL_APPROVAL = "skill/requestApproval"
SERVER_REQUEST_MCP_ELICITATION = "mcpServer/elicitation/request"
SERVER_REQUEST_CHATGPT_AUTH_TOKENS_REFRESH = "account/chatgptAuthTokens/refresh"

HandlerMethod = Literal[
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "item/tool/requestUserInput",
    "item/tool/call",
    "skill/requestApproval",
    "mcpServer/elicitation/request",
    "account/chatgptAuthTokens/refresh",
]
# Type for server request parameter models
ServerRequestParams = (
    CommandExecutionRequestApprovalParams
    | FileChangeRequestApprovalParams
    | PermissionsRequestApprovalParams
    | SkillRequestApprovalParams
    | ToolRequestUserInputParams
    | DynamicToolCallParams
    | McpElicitationFormParams
    | McpElicitationUrlParams
    | ChatgptAuthTokensRefreshParams
)

# Type for server request response models
ServerRequestResponse = (
    CommandExecutionRequestApprovalResponse
    | FileChangeRequestApprovalResponse
    | PermissionsRequestApprovalResponse
    | SkillRequestApprovalResponse
    | ToolRequestUserInputResponse
    | DynamicToolCallResponse
    | McpServerElicitationResponse
    | ChatgptAuthTokensRefreshResponse
)

# Server request handler callback type
ServerRequestHandler = Callable[[ServerRequestParams], Awaitable[ServerRequestResponse]]

# Typed handler callbacks for each server request kind
CommandApprovalHandler = Callable[
    [CommandExecutionRequestApprovalParams],
    Awaitable[CommandExecutionRequestApprovalResponse],
]
FileChangeApprovalHandler = Callable[
    [FileChangeRequestApprovalParams],
    Awaitable[FileChangeRequestApprovalResponse],
]
UserInputHandler = Callable[[ToolRequestUserInputParams], Awaitable[ToolRequestUserInputResponse]]
DynamicToolCallHandler = Callable[[DynamicToolCallParams], Awaitable[DynamicToolCallResponse]]
McpElicitationHandler = Callable[
    [McpServerElicitationRequestParams], Awaitable[McpServerElicitationResponse]
]
ChatgptAuthTokensRefreshHandler = Callable[
    [ChatgptAuthTokensRefreshParams], Awaitable[ChatgptAuthTokensRefreshResponse]
]

# Unified approval handler: one callback for all approval types
ApprovalParams = (
    CommandExecutionRequestApprovalParams
    | FileChangeRequestApprovalParams
    | PermissionsRequestApprovalParams
    | SkillRequestApprovalParams
)
ApprovalResponse = (
    CommandExecutionRequestApprovalResponse
    | FileChangeRequestApprovalResponse
    | PermissionsRequestApprovalResponse
    | SkillRequestApprovalResponse
)
ApprovalHandler = Callable[[ApprovalParams], Awaitable[ApprovalResponse]]

# Validator: either a model class or a TypeAdapter for discriminated unions
ParamsValidator = (
    type[ServerRequestParams]
    | TypeAdapter[ServerRequestParams]
    | TypeAdapter[McpServerElicitationRequestParams]
)

# Map from wire method names to param validator + response model type
SERVER_REQUEST_TYPES: dict[str, tuple[ParamsValidator, type[ServerRequestResponse]]] = {
    SERVER_REQUEST_COMMAND_APPROVAL: (
        CommandExecutionRequestApprovalParams,
        CommandExecutionRequestApprovalResponse,
    ),
    SERVER_REQUEST_FILE_CHANGE_APPROVAL: (
        FileChangeRequestApprovalParams,
        FileChangeRequestApprovalResponse,
    ),
    SERVER_REQUEST_PERMISSIONS_APPROVAL: (
        PermissionsRequestApprovalParams,
        PermissionsRequestApprovalResponse,
    ),
    SERVER_REQUEST_USER_INPUT: (
        ToolRequestUserInputParams,
        ToolRequestUserInputResponse,
    ),
    SERVER_REQUEST_DYNAMIC_TOOL_CALL: (DynamicToolCallParams, DynamicToolCallResponse),
    SERVER_REQUEST_SKILL_APPROVAL: (
        SkillRequestApprovalParams,
        SkillRequestApprovalResponse,
    ),
    SERVER_REQUEST_MCP_ELICITATION: (
        mcp_elicitation_adapter,
        McpServerElicitationResponse,
    ),
    SERVER_REQUEST_CHATGPT_AUTH_TOKENS_REFRESH: (
        ChatgptAuthTokensRefreshParams,
        ChatgptAuthTokensRefreshResponse,
    ),
}


def create_auto_approve_dict() -> dict[str, ServerRequestHandler]:
    """Register default handlers that auto-approve all server requests.

    Convenience method for non-interactive use cases where all approvals
    should be automatically granted and tool calls return empty results.
    """

    async def auto_approve_command(
        _params: ServerRequestParams,
    ) -> ServerRequestResponse:
        return CommandExecutionRequestApprovalResponse(decision="accept")

    async def auto_approve_file_change(
        _params: ServerRequestParams,
    ) -> ServerRequestResponse:
        return FileChangeRequestApprovalResponse(decision="accept")

    async def auto_approve_permissions(
        params: ServerRequestParams,
    ) -> ServerRequestResponse:
        assert isinstance(params, PermissionsRequestApprovalParams)
        granted = GrantedPermissionProfile.from_request(params.permissions)
        return PermissionsRequestApprovalResponse(permissions=granted)

    async def auto_approve_user_input(
        params: ServerRequestParams,
    ) -> ServerRequestResponse:
        assert isinstance(params, ToolRequestUserInputParams)
        answers: dict[str, ToolRequestUserInputAnswer] = {}
        for question in params.questions:
            if question.id.startswith("mcp_tool_call_approval_") and question.options:
                allow = next((opt.label for opt in question.options if opt.label == "Allow"), None)
                if allow is not None:
                    answers[question.id] = ToolRequestUserInputAnswer(answers=[allow])
        return ToolRequestUserInputResponse(answers=answers)

    async def auto_approve_dynamic_tool(
        _params: ServerRequestParams,
    ) -> ServerRequestResponse:
        return DynamicToolCallResponse(content_items=[], success=False)

    async def auto_approve_skill(
        _params: ServerRequestParams,
    ) -> ServerRequestResponse:
        return SkillRequestApprovalResponse(decision="allow")

    async def auto_handle_elicitation(
        params: ServerRequestParams,
    ) -> ServerRequestResponse:
        if (
            isinstance(params, McpElicitationFormParams)
            and isinstance(params.meta, dict)
            and params.meta.get("codex_approval_kind") == "mcp_tool_call"
            and isinstance(params.requested_schema, dict)
            and not params.requested_schema.get("properties")
        ):
            return McpServerElicitationResponse(action="accept")
        return McpServerElicitationResponse(action="decline")

    dct: dict[str, ServerRequestHandler] = {}
    dct[SERVER_REQUEST_COMMAND_APPROVAL] = auto_approve_command
    dct[SERVER_REQUEST_FILE_CHANGE_APPROVAL] = auto_approve_file_change
    dct[SERVER_REQUEST_PERMISSIONS_APPROVAL] = auto_approve_permissions
    dct[SERVER_REQUEST_USER_INPUT] = auto_approve_user_input
    dct[SERVER_REQUEST_DYNAMIC_TOOL_CALL] = auto_approve_dynamic_tool
    dct[SERVER_REQUEST_SKILL_APPROVAL] = auto_approve_skill
    dct[SERVER_REQUEST_MCP_ELICITATION] = auto_handle_elicitation
    return dct
