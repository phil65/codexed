"""WebSocketTransport against a local websockets server."""

import asyncio
import json
from typing import Any

import pytest


pytest.importorskip("websockets")

from websockets.asyncio.server import ServerConnection, serve

from codexed.client.dispatch import Dispatch
from codexed.exceptions import CodexError, CodexProcessError, TransportClosedError
from codexed.transport import WebSocketTransport


async def test_round_trip_auth_and_bad_frames() -> None:
    headers: list[str | None] = []
    received: list[Any] = []

    async def handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        headers.append(ws.request.headers.get("Authorization"))
        headers.append(ws.request.headers.get("X-Extra"))
        received.append(json.loads(await ws.recv()))
        await ws.send("not json")  # skipped
        await ws.send("[1, 2]")  # not an object: skipped
        await ws.send(b'{"id": 1, "result": {}}')  # bytes frames are decoded
        await ws.close()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport = WebSocketTransport(
            f"ws://127.0.0.1:{port}", auth_token="tok", extra_headers={"X-Extra": "1"}
        )
        with pytest.raises(TransportClosedError):
            await transport.send({"method": "x"})
        await transport.start()
        assert transport.is_connected
        await transport.send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert await asyncio.wait_for(transport.receive(), 5) == {"id": 1, "result": {}}
        assert await asyncio.wait_for(transport.receive(), 5) is None  # closed by the server
        await transport.stop()
        await transport.stop()
        assert not transport.is_connected
        assert await transport.receive() is None

    assert headers == ["Bearer tok", "1"]
    assert received == [{"jsonrpc": "2.0", "id": 1, "method": "initialize"}]


async def test_large_frame_over_1mib_is_received() -> None:
    payload = "a" * (1_500_000)

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"id": 1, "result": {"data": payload}}))
        await ws.close()

    async with serve(handler, "127.0.0.1", 0, max_size=None) as server:
        port = server.sockets[0].getsockname()[1]
        transport = WebSocketTransport(f"ws://127.0.0.1:{port}")
        await transport.start()
        try:
            msg = await asyncio.wait_for(transport.receive(), 5)
            assert msg == {"id": 1, "result": {"data": payload}}
        finally:
            await transport.stop()


async def test_connect_failure_raises_codex_process_error() -> None:
    # Bind an ephemeral port, then close it so connection is refused immediately.
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    transport = WebSocketTransport(f"ws://127.0.0.1:{port}")
    with pytest.raises(CodexProcessError) as exc_info:
        await transport.start()
    assert isinstance(exc_info.value, CodexError)
    assert exc_info.value.__cause__ is not None


async def test_close_reason_reports_websocket_close_details() -> None:
    async def handler(ws: ServerConnection) -> None:
        await ws.recv()
        await ws.close(code=1008, reason="bad token")

    async def noop(*_args: Any) -> None:
        pass

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport = WebSocketTransport(f"ws://127.0.0.1:{port}")
        dispatch = Dispatch(transport, on_notification=noop, on_server_request=noop)
        await dispatch.start()
        try:
            with pytest.raises(TransportClosedError, match=r"1008.*bad token"):
                await asyncio.wait_for(dispatch.send_request("initialize"), 5)
        finally:
            await dispatch.stop()
