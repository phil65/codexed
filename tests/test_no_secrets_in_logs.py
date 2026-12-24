"""Headers, tokens and environment values stay out of logs, exceptions and reprs."""

from pathlib import Path
import sys

from pydantic import ValidationError
import pytest

from codexed import CodexClient, HttpMcpServer, StdioMcpServer
from codexed.transport import WebSocketTransport


FAKE_SERVER = Path(__file__).with_name("fake_app_server.py")
SECRET = "s3cret-value"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang script")
async def test_start_logs_only_the_names_of_the_mcp_servers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    script = tmp_path / "codex"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SERVER}" "$@"\n')
    script.chmod(0o755)
    servers = {
        "web": HttpMcpServer(url="https://mcp.example", http_headers={"Authorization": SECRET}),
        "local": StdioMcpServer(command="srv", args=["--key", SECRET], env={"API_KEY": SECRET}),
    }
    caplog.set_level("DEBUG")
    async with CodexClient(str(script), mcp_servers=servers, env_vars={"MY_KEY": SECRET}):
        pass
    [message] = [m for m in caplog.messages if m.startswith("Starting Codex app-server")]
    assert message == (
        f"Starting Codex app-server: {script} (profile: None, MCP servers: web, local)"
    )
    assert SECRET not in caplog.text


async def test_websocket_token_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    pytest.importorskip("websockets")
    from websockets.asyncio.server import ServerConnection, serve

    tokens: list[str | None] = []

    async def handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        tokens.append(ws.request.headers.get("Authorization"))
        await ws.recv()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport = WebSocketTransport(f"ws://127.0.0.1:{port}", auth_token=SECRET)
        caplog.set_level("DEBUG")
        await transport.start()
        await transport.send({"token": SECRET})
        await transport.stop()
    assert tokens == [f"Bearer {SECRET}"]
    # The server of the test logs the request as well.
    client_logs = [r.getMessage() for r in caplog.records if r.name != "websockets.server"]
    assert not [message for message in client_logs if SECRET in message]


def test_repr_of_mcp_servers_has_names_only() -> None:
    http = HttpMcpServer(url="https://mcp.example", http_headers={"Authorization": SECRET})
    stdio = StdioMcpServer(command="srv", env={"API_KEY": SECRET})
    assert "http_headers={'Authorization': '***'}" in repr(http)
    assert "env={'API_KEY': '***'}" in repr(stdio)
    assert SECRET not in f"{http!r} {http} {stdio!r} {stdio}"
    assert http.model_dump()["http_headers"] == {"Authorization": SECRET}


def test_validation_error_of_mcp_servers_has_no_values() -> None:
    with pytest.raises(ValidationError) as exc_info:
        HttpMcpServer.model_validate({"http_headers": {"Authorization": SECRET}})
    assert SECRET not in str(exc_info.value)


async def test_message_of_unknown_shape_is_not_quoted() -> None:
    with pytest.raises(TypeError, match=r"keys \['token'\]") as exc_info:
        await CodexClient().dispatch._process_message({"token": SECRET})
    assert SECRET not in str(exc_info.value)
