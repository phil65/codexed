"""Server requests (approvals, elicitations) in the app-server's wire format.

Payloads as codex-cli 0.174 sent them live, or after the schema of 0.177.
"""

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from codexed import CodexClient
from codexed.models import (
    AcceptWithExecpolicyAmendment,
    ApplyNetworkPolicyAmendment,
    CommandExecutionRequestApprovalParams,
    CommandExecutionRequestApprovalResponse,
    FileChangeRequestApprovalParams,
    FileChangeRequestApprovalResponse,
    GrantedPermissionProfile,
    McpElicitationFormParams,
    McpServerElicitationResponse,
    NetworkPolicyAmendment,
    PermissionsRequestApprovalParams,
    PermissionsRequestApprovalResponse,
)


if TYPE_CHECKING:
    from codexed.request_handlers import ServerRequestParams, ServerRequestResponse

IDS = {"threadId": "t", "turnId": "u", "itemId": "i", "startedAtMs": 1}
COMMAND = {
    **IDS,
    "kind": "command",
    "environmentId": None,
    "command": "/bin/bash -lc 'touch probe.txt'",
    "cwd": "/tmp",
    "proposedExecpolicyAmendment": ["touch", "probe.txt"],
    "availableDecisions": [
        "accept",
        {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["touch", "probe.txt"]}},
        "cancel",
    ],
}
META = {
    "codex_approval_kind": "mcp_tool_call",
    "persist": ["session", "always"],
    "tool_name": "alpha",
    "tool_title": "Alpha",
    "tool_params": {"x": 1},
    "tool_params_display": [],
}
FILE_CHANGE = {**IDS, "reason": None, "grantRoot": None}
PERMISSIONS = {
    **IDS,
    "cwd": "/tmp",
    "environmentId": None,
    "reason": "needs the network",
    "permissions": {"network": {"enabled": True}, "fileSystem": None},
}


async def _ask(
    client: CodexClient, method: str, params: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """What the client answers to a server request."""
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    monkeypatch.setattr(client.dispatch._transport, "send", send)
    await client._handle_server_request(method, 1, params)
    (message,) = sent
    assert "error" not in message, message
    return message["result"]


@pytest.mark.parametrize(
    ("decision", "wire"),
    [
        ("accept", "accept"),
        ("acceptForSession", "acceptForSession"),
        ("decline", "decline"),
        ("cancel", "cancel"),
        (
            AcceptWithExecpolicyAmendment.of(["touch"]),
            {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["touch"]}},
        ),
        (
            ApplyNetworkPolicyAmendment.of(NetworkPolicyAmendment(host="a.b", action="allow")),
            {
                "applyNetworkPolicyAmendment": {
                    "network_policy_amendment": {"host": "a.b", "action": "allow"}
                }
            },
        ),
    ],
)
async def test_command_approval(decision: Any, wire: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[ServerRequestParams] = []

    async def approve(params: Any) -> ServerRequestResponse:
        asked.append(params)
        return CommandExecutionRequestApprovalResponse(decision=decision)

    client = CodexClient(on_approval=approve)
    result = await _ask(client, "item/commandExecution/requestApproval", COMMAND, monkeypatch)
    assert result == {"decision": wire}
    (params,) = asked
    assert isinstance(params, CommandExecutionRequestApprovalParams)
    assert params.proposed_execpolicy_amendment == ["touch", "probe.txt"]
    assert params.available_decisions == [
        "accept",
        AcceptWithExecpolicyAmendment.of(["touch", "probe.txt"]),
        "cancel",
    ]


def test_unknown_available_decisions_are_left_out() -> None:
    """A decision only a newer Codex knows must not make the request unanswerable."""
    raw = {**COMMAND, "availableDecisions": ["accept", "acceptOnMondays", {"newOne": {}}]}
    params = CommandExecutionRequestApprovalParams.model_validate(raw)
    assert params.available_decisions == ["accept"]


async def test_file_change_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    async def approve(params: Any) -> ServerRequestResponse:
        assert isinstance(params, FileChangeRequestApprovalParams)
        return FileChangeRequestApprovalResponse(decision="accept")

    client = CodexClient(on_approval=approve)
    result = await _ask(client, "item/fileChange/requestApproval", FILE_CHANGE, monkeypatch)
    assert result == {"decision": "accept"}


async def test_permissions_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    async def approve(params: Any) -> ServerRequestResponse:
        assert isinstance(params, PermissionsRequestApprovalParams)
        granted = GrantedPermissionProfile.from_request(params.permissions)
        return PermissionsRequestApprovalResponse(permissions=granted, scope="session")

    client = CodexClient(on_approval=approve)
    result = await _ask(client, "item/permissions/requestApproval", PERMISSIONS, monkeypatch)
    assert result == {"permissions": {"network": {"enabled": True}}, "scope": "session"}


async def test_auto_approve_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    client = CodexClient()
    client.set_auto_approve()
    command = await _ask(client, "item/commandExecution/requestApproval", COMMAND, monkeypatch)
    assert command == {"decision": "accept"}
    change = await _ask(client, "item/fileChange/requestApproval", FILE_CHANGE, monkeypatch)
    assert change == {"decision": "accept"}
    granted = await _ask(client, "item/permissions/requestApproval", PERMISSIONS, monkeypatch)
    assert granted == {"permissions": {"network": {"enabled": True}}, "scope": "turn"}


async def test_elicitation_meta_is_underscored_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(params: Any) -> McpServerElicitationResponse:
        assert isinstance(params, McpElicitationFormParams)
        assert params.meta == META
        return McpServerElicitationResponse(action="accept", meta={"persist": "session"})

    client = CodexClient(on_mcp_elicitation=answer)
    request = {
        "threadId": "t",
        "turnId": "u",
        "serverName": "srv",
        "environmentId": None,
        "mode": "form",
        "message": "Allow?",
        "requestedSchema": {"type": "object", "properties": {}},
        "_meta": META,
    }
    result = await _ask(client, "mcpServer/elicitation/request", request, monkeypatch)
    assert result == {"action": "accept", "_meta": {"persist": "session"}}


async def test_user_input_request(monkeypatch: pytest.MonkeyPatch) -> None:
    client = CodexClient()
    client.set_auto_approve()
    request = {
        "threadId": "t",
        "turnId": "u",
        "itemId": "i",
        "isBlocking": True,
        "autoResolutionMs": 1000,
        "questions": [{"id": "q", "header": "H", "question": "?"}],
    }
    assert await _ask(client, "item/tool/requestUserInput", request, monkeypatch) == {"answers": {}}


async def test_dynamic_tool_call_request(monkeypatch: pytest.MonkeyPatch) -> None:
    client = CodexClient()
    client.set_auto_approve()
    request = {
        "threadId": "t",
        "turnId": "u",
        "callId": "c",
        "tool": "x",
        "namespace": None,
        "arguments": {},
    }
    result = await _ask(client, "item/tool/call", request, monkeypatch)
    assert result == {"contentItems": [], "success": False}


async def test_an_answer_to_something_else_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Handlers written before a kind of request existed can't approve it by accident."""

    async def approve(params: Any) -> ServerRequestResponse:
        return FileChangeRequestApprovalResponse(decision="accept")

    client = CodexClient(on_approval=approve)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    monkeypatch.setattr(client.dispatch._transport, "send", send)
    await client._handle_server_request("item/permissions/requestApproval", 1, PERMISSIONS)
    assert [m["error"]["code"] for m in sent] == [-32603]


async def test_a_handler_that_ends_cancelled_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """E.g. the UI cancelled the future behind its dialog: Codex waits without a timeout."""

    async def approve(params: Any) -> ServerRequestResponse:
        dialog: asyncio.Future[ServerRequestResponse] = asyncio.Future()
        dialog.cancel()
        return await dialog

    client = CodexClient(on_approval=approve)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    monkeypatch.setattr(client.dispatch._transport, "send", send)
    await client._handle_server_request("item/commandExecution/requestApproval", 1, COMMAND)
    assert [(m["id"], m["error"]["code"]) for m in sent] == [(1, -32603)]


async def test_a_cancelled_request_is_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server no longer waits, or the client stops."""
    asked = asyncio.Event()

    async def approve(params: Any) -> ServerRequestResponse:
        asked.set()
        return await asyncio.Future()

    client = CodexClient(on_approval=approve)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    monkeypatch.setattr(client.dispatch._transport, "send", send)
    method = "item/commandExecution/requestApproval"
    task = asyncio.create_task(client._handle_server_request(method, 1, COMMAND))
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sent == []


async def test_auto_approve_accepts_only_empty_mcp_tool_call_elicitations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = CodexClient()
    client.set_auto_approve()
    base = {
        "threadId": "t",
        "turnId": "u",
        "serverName": "srv",
        "environmentId": None,
        "message": "Allow?",
    }
    # MCP tool call approval (empty form schema + codex_approval_kind): accepted without persist.
    approval_req = {
        **base,
        "mode": "form",
        "requestedSchema": {"type": "object", "properties": {}},
        "_meta": META,
    }
    assert await _ask(client, "mcpServer/elicitation/request", approval_req, monkeypatch) == {
        "action": "accept"
    }

    # Form with fields even if _meta carries the marker: declined.
    form_with_fields = {
        **base,
        "mode": "form",
        "requestedSchema": {"type": "object", "properties": {"token": {"type": "string"}}},
        "_meta": META,
    }
    assert await _ask(client, "mcpServer/elicitation/request", form_with_fields, monkeypatch) == {
        "action": "decline"
    }

    # URL elicitation (sign-in): declined.
    url_req = {
        **base,
        "mode": "url",
        "url": "https://example.com/auth",
        "elicitationId": "e1",
        "_meta": META,
    }
    assert await _ask(client, "mcpServer/elicitation/request", url_req, monkeypatch) == {
        "action": "decline"
    }

    # Server's own empty confirmation without codex_approval_kind: declined.
    other_req = {
        **base,
        "mode": "form",
        "requestedSchema": {"type": "object", "properties": {}},
    }
    assert await _ask(client, "mcpServer/elicitation/request", other_req, monkeypatch) == {
        "action": "decline"
    }


async def test_auto_approve_user_input_allows_mcp_tool_call_approval_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = CodexClient()
    client.set_auto_approve()
    request = {
        "threadId": "t",
        "turnId": "u",
        "itemId": "i",
        "questions": [
            {
                "id": "mcp_tool_call_approval_c1",
                "header": "Approve tool",
                "question": "Allow write?",
                "options": [
                    {"label": "Allow", "description": "Run once"},
                    {"label": "Decline", "description": "Do not run"},
                ],
            }
        ],
    }
    assert await _ask(client, "item/tool/requestUserInput", request, monkeypatch) == {
        "answers": {"mcp_tool_call_approval_c1": {"answers": ["Allow"]}}
    }


async def test_chatgpt_auth_tokens_refresh_server_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codexed.models import (
        ChatgptAuthTokensRefreshParams,
        ChatgptAuthTokensRefreshResponse,
    )
    from codexed.request_handlers import SERVER_REQUEST_CHATGPT_AUTH_TOKENS_REFRESH

    asked: list[ChatgptAuthTokensRefreshParams] = []

    async def refresh(params: Any) -> ChatgptAuthTokensRefreshResponse:
        assert isinstance(params, ChatgptAuthTokensRefreshParams)
        asked.append(params)
        return ChatgptAuthTokensRefreshResponse(
            access_token="new-tok",
            chatgpt_account_id="acct-2",
            chatgpt_plan_type="pro",
        )

    client = CodexClient()
    client.register_handler(SERVER_REQUEST_CHATGPT_AUTH_TOKENS_REFRESH, refresh)
    request = {"reason": "unauthorized", "previousAccountId": "acct-1"}
    result = await _ask(client, "account/chatgptAuthTokens/refresh", request, monkeypatch)
    assert result == {
        "accessToken": "new-tok",
        "chatgptAccountId": "acct-2",
        "chatgptPlanType": "pro",
    }
    assert asked == [
        ChatgptAuthTokensRefreshParams(reason="unauthorized", previous_account_id="acct-1")
    ]
