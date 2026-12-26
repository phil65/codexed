"""The builtin tools of a thread: what thread_start / thread_resume / thread_fork send."""

from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
import pytest

from codexed import CodexClient, HttpMcpServer, Session, StdioTransport, TransportClosedError
from codexed.models import (
    ApplyPatchToolConfig,
    McpResourceToolsConfig,
    ThreadResponse,
    ToolConfig,
    WebSearchToolConfig,
)


if TYPE_CHECKING:
    from pydantic import BaseModel

    from codexed.models import McpServerConfig


TOOLS: list[ToolConfig] = [
    WebSearchToolConfig(mode="live"),
    ApplyPatchToolConfig(),
    McpResourceToolsConfig(),
]


def fake_client(**kwargs: Any) -> tuple[CodexClient, list[tuple[str, dict[str, Any]]]]:
    client = CodexClient(**kwargs)
    sent: list[tuple[str, dict[str, Any]]] = []

    async def send_request(method: str, params: BaseModel | None = None, **_: Any) -> Any:
        sent.append((method, params.model_dump(by_alias=True, exclude_none=True) if params else {}))
        return {"status": "unsubscribed"} if method == "thread/unsubscribe" else {}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    return client, sent


async def test_a_list_turns_off_the_other_tools() -> None:
    client, sent = fake_client()
    with pytest.raises(ValidationError):  # empty fake responses, only the params matter
        await client.thread_start(tools=TOOLS)
    with pytest.raises(ValidationError):
        await client.thread_resume("thread-1", tools=TOOLS)
    with pytest.raises(ValidationError):
        await client.thread_fork("thread-1", tools=TOOLS)
    assert [method for method, _ in sent] == ["thread/start", "thread/resume", "thread/fork"]
    for _, params in sent:
        assert params["config"]["web_search"] == "live"
        assert params["config"]["features"]["shell_tool"] is False
        assert params["config"]["agents"] == {"enabled": False}


async def test_nothing_is_started_with_tools_codex_cannot_restrict() -> None:
    client, sent = fake_client()
    with pytest.raises(ValueError, match="Codex has no switch"):
        await client.thread_start(tools=[])
    assert sent == []


async def test_resume_with_tools_needs_an_unloaded_thread() -> None:
    """Codex ignores the config of a thread/resume for a thread that is loaded."""
    client, sent = fake_client()
    client._active_threads.add("thread-1")
    with pytest.raises(ValueError, match="Codex ignores tools for thread thread-1"):
        await client.thread_resume("thread-1", tools=TOOLS)
    assert sent == []

    response = ThreadResponse.model_construct(thread=type("T", (), {"id": "thread-1"})())
    await Session(client, response).unsubscribe()
    with pytest.raises(ValidationError):
        await client.thread_resume("thread-1", tools=TOOLS)
    assert [method for method, _ in sent] == ["thread/unsubscribe", "thread/resume"]


@pytest.mark.parametrize("method", ["thread/closed", "thread/archived", "thread/deleted"])
async def test_a_thread_the_server_unloaded_can_be_resumed_with_tools(method: str) -> None:
    client, sent = fake_client()
    client._active_threads.update({"thread-1", "thread-2"})
    await client._handle_notification(method, {"threadId": "thread-1"})
    with pytest.raises(ValidationError):  # sent, unlike the resume of the other thread
        await client.thread_resume("thread-1", tools=TOOLS)
    with pytest.raises(ValueError, match="Codex ignores tools for thread thread-2"):
        await client.thread_resume("thread-2", tools=TOOLS)
    assert [method for method, _ in sent] == ["thread/resume"]


async def test_no_thread_is_loaded_after_the_connection_ended() -> None:
    client, sent = fake_client()
    client._active_threads.add("thread-1")
    client.dispatch._close(TransportClosedError("Connection closed"))
    with pytest.raises(ValidationError):
        await client.thread_resume("thread-1", tools=TOOLS)
    assert [method for method, _ in sent] == ["thread/resume"]


@pytest.mark.parametrize("own_transport", [False, True])
async def test_threads_with_mcp_servers_keep_those_of_the_client(own_transport: bool) -> None:
    servers: dict[str, McpServerConfig] = {"docs": HttpMcpServer(url="u")}
    if own_transport:
        client, sent = fake_client(transport=StdioTransport("codex", mcp_servers=servers))
    else:
        client, sent = fake_client(mcp_servers=servers)
    own = {"own": HttpMcpServer(url="u")}
    with pytest.raises(ValidationError):  # empty fake responses, only the params matter
        await client.thread_start(mcp_servers=own)
    with pytest.raises(ValidationError):
        await client.thread_resume("thread-1", mcp_servers=own)
    with pytest.raises(ValidationError):
        await client.thread_fork("thread-1", mcp_servers=own)
    for _, params in sent:
        assert set(params["config"]["mcp_servers"]) == {"docs", "own"}
