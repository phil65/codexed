"""Transport and dispatch lifecycle against a scripted app-server process."""

import asyncio
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from codexed import CodexClient, Session
from codexed.client.dispatch import Dispatch
from codexed.exceptions import CodexProcessError, TransportClosedError
from codexed.models import ThreadResponse, UncommittedChangesReviewTarget
from codexed.transport import StdioTransport


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang script")

FAKE_SERVER = Path(__file__).with_name("fake_app_server.py")


@pytest.fixture
def fake_codex(tmp_path: Path) -> str:
    """An executable that runs the fake server (the transport appends ``app-server``)."""
    script = tmp_path / "codex"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SERVER}" "$@"\n')
    script.chmod(0o755)
    return str(script)


def client_for(command: str, scenario: str, **env: str) -> CodexClient:
    return CodexClient(codex_command=command, env_vars={"FAKE_SCENARIO": scenario, **env})


def session_for(client: CodexClient) -> Session:
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": "thread-1"})())
    return Session(client, response)


async def test_server_exit_fails_pending_request(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        with pytest.raises(TransportClosedError, match=r"(?s)exit code 3.*panic: something broke"):
            await asyncio.wait_for(client.dispatch.send_request("die"), 5)
        # Later requests fail at once instead of writing to a dead pipe.
        with pytest.raises(TransportClosedError):
            await asyncio.wait_for(client.dispatch.send_request("model/list"), 5)


async def test_server_exit_ends_turn_stream_with_error(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        session = session_for(client)

        async def fake_start(method: str, params: Any = None) -> Any:
            return await real_send("turn/start-then-die", params)

        real_send = client.dispatch.send_request
        client.dispatch.send_request = fake_start  # type: ignore[method-assign]

        async def consume() -> None:
            async for _ in session.turn_stream("hi"):
                pass

        with pytest.raises(TransportClosedError):
            await asyncio.wait_for(consume(), 5)


async def test_garbage_on_stdout_is_skipped(fake_codex: str) -> None:
    async def run() -> Any:
        async with client_for(fake_codex, "garbage") as client:
            return await client.dispatch.send_request("ping")

    assert await asyncio.wait_for(run(), 10) == {"echo": "ping"}


async def test_stderr_flood_does_not_block_the_server(fake_codex: str) -> None:
    async def run() -> Any:
        async with client_for(fake_codex, "stderr_flood") as client:
            return await client.dispatch.send_request("ping")

    assert await asyncio.wait_for(run(), 30) == {"echo": "ping"}


async def test_turn_events_right_after_the_response_reach_the_stream(fake_codex: str) -> None:
    listener_events: list[str] = []
    async with client_for(fake_codex, "") as client:
        client.add_event_listener(lambda e: listener_events.append(e.method))
        session = session_for(client)

        async def consume() -> list[str]:
            return [event.method async for event in session.turn_stream("hi")]

        methods = await asyncio.wait_for(consume(), 5)
    assert methods == ["turn/started", "turn/completed"]
    assert listener_events == []


async def test_server_request_handler_may_call_the_client(fake_codex: str) -> None:
    """A handler awaiting a client request must not block the read loop (deadlock)."""
    transport = StdioTransport(fake_codex, env_vars={"FAKE_SCENARIO": "server_request"})
    done = asyncio.Event()
    answers: list[Any] = []

    async def on_notification(method: str, params: dict[str, Any]) -> None:
        pass

    async def on_server_request(method: str, request_id: int | str, params: Any) -> None:
        answers.append(await dispatch.send_request("config/read"))
        await dispatch.send_response(request_id, {})
        done.set()

    dispatch = Dispatch(
        transport, on_notification=on_notification, on_server_request=on_server_request
    )
    await dispatch.start()
    try:
        await asyncio.wait_for(dispatch.send_request("initialize"), 5)
        await asyncio.wait_for(done.wait(), 5)
    finally:
        await dispatch.stop()
    assert answers == [{"echo": "config/read"}]


async def test_cancelled_request_is_forgotten(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        task = asyncio.create_task(client.dispatch.send_request("never-answered-yet"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.dispatch._pending_requests == {}


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups")
async def test_stop_kills_the_server_children(fake_codex: str, tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    async with client_for(fake_codex, "child", CHILD_PID_FILE=str(pid_file)) as client:
        await client.dispatch.send_request("ping")
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("child of the app-server survived stop()")


async def _interrupts(client: CodexClient) -> list[dict[str, Any]]:
    result = await asyncio.wait_for(client.dispatch.send_request("fake/interrupts"), 5)
    return result["interrupts"]


async def test_cancelled_turn_stream_interrupts_the_turn(fake_codex: str) -> None:
    async with client_for(fake_codex, "slow_turn") as client:
        session = session_for(client)
        started = asyncio.Event()

        async def consume() -> None:
            async for event in session.turn_stream("hi"):
                if event.method == "turn/started":
                    started.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _interrupts(client) == [
            {"method": "turn/interrupt", "threadId": "thread-1", "turnId": "turn-1"}
        ]


async def test_abandoned_turn_stream_interrupts_the_turn(fake_codex: str) -> None:
    async with client_for(fake_codex, "slow_turn") as client:
        session = session_for(client)
        stream = session.turn_stream("hi")
        async for event in stream:
            assert event.method == "turn/started"
            break
        await stream.aclose()
        assert await _interrupts(client) == [
            {"method": "turn/interrupt", "threadId": "thread-1", "turnId": "turn-1"}
        ]


async def test_abandoned_review_interrupts_what_runs_on_the_thread(fake_codex: str) -> None:
    """Codex runs a review under another turn ID than its response and events name."""
    async with client_for(fake_codex, "slow_review") as client:
        stream = session_for(client).review_stream(UncommittedChangesReviewTarget())
        async for event in stream:
            assert event.method == "item/started"
            break
        await stream.aclose()
        assert await _interrupts(client) == [
            {"method": "turn/interrupt", "threadId": "thread-1", "turnId": ""}
        ]


async def test_completed_turn_is_not_interrupted(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        session = session_for(client)
        async for _ in session.turn_stream("hi"):
            pass
        assert await _interrupts(client) == []


async def test_cancelled_during_leftover_delivery_forgets_and_interrupts_the_turn(
    fake_codex: str,
) -> None:
    async with client_for(fake_codex, "leftover_turn") as client:
        session = session_for(client)
        in_listener = asyncio.Event()

        async def slow_listener(event: Any) -> None:
            in_listener.set()
            await asyncio.Event().wait()

        client._event_listeners.append(slow_listener)

        async def consume() -> None:
            async for _ in session.turn_stream("hi"):
                pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(in_listener.wait(), 5)
        client._event_listeners.remove(slow_listener)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._turn_queues == {}
        assert await _interrupts(client) == [
            {"method": "turn/interrupt", "threadId": "thread-1", "turnId": "turn-1"}
        ]


async def test_send_failing_after_close_is_a_process_error(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        dispatch = client.dispatch

        async def send(message: dict[str, Any]) -> None:
            dispatch._close(TransportClosedError("gone"))
            raise BrokenPipeError

        dispatch._transport.send = send  # type: ignore[method-assign]
        with pytest.raises(CodexProcessError, match="Failed to send"):
            await dispatch.send_request("ping")
        assert dispatch._pending_requests == {}


async def test_request_cancelled_while_sending_is_forgotten(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        dispatch = client.dispatch
        sending = asyncio.Event()

        async def send(message: dict[str, Any]) -> None:
            sending.set()
            await asyncio.Event().wait()

        dispatch._transport.send = send  # type: ignore[method-assign]
        task = asyncio.create_task(dispatch.send_request("ping"))
        await asyncio.wait_for(sending.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert dispatch._pending_requests == {}


async def test_closed_error_wins_over_not_connected(
    fake_codex: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with client_for(fake_codex, "") as client:
        with pytest.raises(TransportClosedError):
            await asyncio.wait_for(client.dispatch.send_request("die"), 5)
        monkeypatch.setattr(StdioTransport, "is_connected", property(lambda _self: False))
        with pytest.raises(TransportClosedError, match="exit code 3"):
            await client.dispatch.send_request("model/list")


async def test_stderr_line_over_the_limit_does_not_stop_draining(fake_codex: str) -> None:
    async with client_for(fake_codex, "stderr_long_line") as client:
        transport = client.dispatch._transport
        assert isinstance(transport, StdioTransport)
        for _ in range(100):
            if "after" in transport.stderr_tail:
                break
            await asyncio.sleep(0.05)
        assert "after" in transport.stderr_tail
        assert await asyncio.wait_for(client.dispatch.send_request("ping"), 5)


async def test_cancelled_sample_cancels_the_upstream_request(fake_codex: str) -> None:
    async with client_for(fake_codex, "slow_sample") as client:
        session = session_for(client)
        task = asyncio.create_task(session.sample("hi", expected_turn_id="turn-1"))
        for _ in range(100):  # until the request is on the wire
            if client.dispatch._pending_requests:
                break
            await asyncio.sleep(0.01)
        (request_id,) = client.dispatch._pending_requests
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cancels = [{"method": "thread/sample/cancel", "requestId": request_id}]
        assert await _interrupts(client) == cancels


async def test_resolved_server_request_cancels_its_handler(fake_codex: str) -> None:
    """The server clears a pending request (turn ended): its handler must not wait on."""
    client = client_for(fake_codex, "resolved_request")
    asked = asyncio.Event()
    cancelled = asyncio.Event()

    async def ask_user(params: Any) -> Any:
        asked.set()
        try:
            await asyncio.Event().wait()  # the user never answers
        except asyncio.CancelledError:
            cancelled.set()
            raise

    client.register_handler("item/tool/requestUserInput", ask_user)
    async with client:
        await asyncio.wait_for(asked.wait(), 5)
        await asyncio.wait_for(client.dispatch.send_request("fake/resolve"), 5)
        await asyncio.wait_for(cancelled.wait(), 5)


async def test_failed_initialize_stops_the_server(fake_codex: str) -> None:
    client = client_for(fake_codex, "")
    real_send = client.dispatch.send_request

    async def fail(method: str, params: Any = None) -> Any:
        await real_send(method, params)
        raise CodexProcessError("no")

    client.dispatch.send_request = fail  # type: ignore[method-assign]
    with pytest.raises(CodexProcessError, match="no"):
        await client.__aenter__()
    assert not client.dispatch._transport.is_connected


async def test_cancelled_initialize_stops_the_server(fake_codex: str) -> None:
    client = client_for(fake_codex, "")
    waiting = asyncio.Event()

    async def hang(method: str, params: Any = None) -> Any:
        waiting.set()
        await asyncio.Event().wait()

    client.dispatch.send_request = hang  # type: ignore[method-assign]
    task = asyncio.create_task(client.__aenter__())
    await asyncio.wait_for(waiting.wait(), 5)
    assert client.dispatch._transport.is_connected
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client.dispatch._transport.is_connected


async def test_stop_passes_on_its_cancellation(fake_codex: str) -> None:
    """Cancelled while it waits for the read loop to end: it still stops the server."""
    client = client_for(fake_codex, "")
    await client.__aenter__()
    task = asyncio.create_task(client.__aexit__())
    await asyncio.sleep(0)  # stop() now waits for the read loop
    assert client.dispatch._reader_task is not None
    assert not client.dispatch._reader_task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client.dispatch._transport.is_connected


async def test_entering_a_connected_client_again_keeps_the_connection(fake_codex: str) -> None:
    async with client_for(fake_codex, "") as client:
        real_send = client.dispatch.send_request

        async def refuse(method: str, params: Any = None) -> Any:
            raise CodexProcessError("Already initialized")

        client.dispatch.send_request = refuse  # type: ignore[method-assign]
        with pytest.raises(CodexProcessError, match="Already initialized"):
            await client.__aenter__()
        assert await asyncio.wait_for(real_send("ping"), 5) == {"echo": "ping"}


async def test_an_event_listener_can_stop_the_client(fake_codex: str) -> None:
    client = client_for(fake_codex, "")
    await client.__aenter__()
    stopped = asyncio.Event()

    async def stop(_event: Any) -> None:
        await client.dispatch.stop()
        await asyncio.sleep(0)  # not cancelled: the listener goes on
        stopped.set()

    client.add_event_listener(stop)
    await client.dispatch.send_request("turn/start")  # events of a turn that nobody reads
    await asyncio.wait_for(stopped.wait(), 5)
    assert not client.dispatch.is_connected
    reader = client.dispatch._reader_task
    assert reader is not None
    await asyncio.wait_for(asyncio.wait([reader]), 5)
    assert reader.done()


async def test_oversized_stdio_response_fails_request_and_keeps_connection_alive(
    fake_codex: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codexed import transport

    assert transport.STDOUT_LINE_LIMIT >= 64 * 1024 * 1024
    monkeypatch.setattr(transport, "STDOUT_LINE_LIMIT", 512)
    async with client_for(fake_codex, "") as client:
        with pytest.raises(CodexProcessError, match=r"oversized|limit"):
            await asyncio.wait_for(client.dispatch.send_request("fake/oversized"), 3)
        assert await asyncio.wait_for(client.dispatch.send_request("ping"), 3) == {"echo": "ping"}
