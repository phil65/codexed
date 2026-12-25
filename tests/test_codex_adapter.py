"""Tests for Codex adapter."""

import asyncio
from typing import Any

import pytest

from codexed import CodexClient, HttpMcpServer, StdioMcpServer
from codexed.exceptions import CodexProcessError, CodexRequestError
from codexed.models.events import ItemAgentMessageDeltaNotification


async def test_process_message_routes_response_to_future():
    """JSON-RPC responses are routed to pending request futures."""
    client = CodexClient()
    future: asyncio.Future[dict] = asyncio.Future()
    client.dispatch._pending_requests[1] = future
    result = {"threadId": "thread-123"}
    await client.dispatch._process_message({"jsonrpc": "2.0", "id": 1, "result": result})
    assert future.result() == {"threadId": "thread-123"}


async def test_process_message_error_raises():
    """JSON-RPC error responses set exception on future."""
    client = CodexClient()
    future: asyncio.Future[dict] = asyncio.Future()
    client.dispatch._pending_requests[1] = future
    error = {"code": -32602, "message": "Invalid params"}
    await client.dispatch._process_message({"jsonrpc": "2.0", "id": 1, "error": error})
    with pytest.raises(CodexRequestError) as exc:
        future.result()
    assert exc.value.code == -32602  # noqa: PLR2004


@pytest.mark.parametrize(
    ("error", "code", "text"),
    [
        ({"code": "INTERNAL", "message": "boom"}, -32603, "boom"),
        ({"code": -32600}, -32600, "{'code': -32600}"),
        ("boom", -32603, "boom"),
    ],
)
async def test_malformed_error_response_still_raises(error: Any, code: int, text: str) -> None:
    client = CodexClient()
    future: asyncio.Future[Any] = asyncio.Future()
    client.dispatch._pending_requests[1] = future
    await client.dispatch._process_message({"jsonrpc": "2.0", "id": 1, "error": error})
    with pytest.raises(CodexRequestError) as exc_info:
        future.result()
    assert exc_info.value.code == code
    assert exc_info.value.message == text


async def test_process_message_notification_routed():
    """JSON-RPC notifications are parsed; without a running turn they go to listeners."""
    client = CodexClient()
    received: asyncio.Queue[object] = asyncio.Queue()
    client.add_event_listener(received.put_nowait)

    await client.dispatch._process_message({
        "jsonrpc": "2.0",
        "method": "item/agentMessage/delta",
        "params": {"delta": "Hello", "itemId": "1", "threadId": "t", "turnId": "u"},
    })

    event = await asyncio.wait_for(received.get(), timeout=1.0)
    assert isinstance(event, ItemAgentMessageDeltaNotification)
    assert event.params.delta == "Hello"


async def test_send_request_not_connected_raises():
    """Sending request before connecting raises CodexProcessError."""
    client = CodexClient()
    with pytest.raises(CodexProcessError, match="Not connected"):
        await client.dispatch.send_request("thread/start")


def test_mcp_config_to_toml_stdio():
    """StdioMcpServer serializes to TOML inline format."""
    config = StdioMcpServer(command="npx", args=["-y", "pkg"])
    result = config.to_config_toml("bash")
    assert result == 'mcp_servers.bash={command = "npx", args = ["-y", "pkg"]}'


def test_mcp_config_to_toml_http():
    """HttpMcpServer serializes to TOML inline format."""
    config = HttpMcpServer(url="http://localhost:8000", bearer_token_env_var="TOKEN")
    result = config.to_config_toml("api")
    assert 'url = "http://localhost:8000"' in result
    assert 'bearer_token_env_var = "TOKEN"' in result


if __name__ == "__main__":
    pytest.main([__file__, "-vv"])
