"""WebSocketTransport against a local websockets server."""

import asyncio
import json
from typing import Any

import pytest


pytest.importorskip("websockets")

from websockets.asyncio.server import ServerConnection, serve

from codexed.exceptions import TransportClosedError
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
