"""Realtime sessions: start parameters, WebRTC SDP answer, start failures and requests."""

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from codexed import CodexClient, RealtimeError, Session
from codexed.models import (
    ThreadRealtimeInitialItem,
    ThreadRealtimeTranscriptDeltaMessage,
    ThreadResponse,
    WebrtcThreadRealtimeStartTransport,
)


if TYPE_CHECKING:
    from codexed.client.realtime import RealtimeSession


THREAD_ID = "thread-1"
VOICES = {"defaultV1": "cove", "defaultV2": "cove", "v1": ["cove"], "v2": ["cove"], "v3": ["cove"]}
STARTED = (
    "thread/realtime/started",
    {"threadId": THREAD_ID, "realtimeSessionId": "rt-1", "version": "v3"},
)
SDP = ("thread/realtime/sdp", {"threadId": THREAD_ID, "sdp": "v=0 answer"})
CLOSED = ("thread/realtime/closed", {"threadId": THREAD_ID, "reason": "stopped"})
DELTA = ("thread/realtime/transcript/delta", {"threadId": THREAD_ID, "delta": "hi", "role": "user"})
LIST_RESULT = {
    "coverage": "ready",
    "data": [],
    "projectedThroughItemIndex": 0,
    "snapshotEnd": 0,
}

type Notification = tuple[str, dict[str, Any]]


class FakeServer:
    """Records requests and answers them, emitting scripted notifications."""

    def __init__(
        self, on_start: list[Notification], on_stop: list[Notification] | None = None
    ) -> None:
        self.client = CodexClient()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.scripts = {
            "thread/realtime/start": on_start,
            "thread/realtime/stop": on_stop or [CLOSED],
        }
        self.client.dispatch.send_request = self.send_request  # type: ignore[method-assign]
        self._tasks: list[asyncio.Task[None]] = []
        response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
        self.session = Session(self.client, response)

    async def send_request(self, method: str, params: Any = None) -> dict[str, Any]:
        self.requests.append((
            method,
            params.model_dump(by_alias=True, exclude_none=True) if params else {},
        ))
        if notifications := self.scripts.get(method):

            async def emit() -> None:
                for name, payload in notifications:
                    await self.client._handle_notification(name, payload)

            self._tasks.append(asyncio.get_running_loop().create_task(emit()))
        match method:
            case "thread/realtime/listVoices":
                return {"voices": VOICES}
            case "thread/realtime/list":
                return LIST_RESULT
        return {}

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]


async def test_default_start_sends_only_the_given_fields() -> None:
    server = FakeServer([STARTED])
    async with server.session.realtime("audio", prompt="be brief") as rt:
        assert rt.realtime_session_id == "rt-1"
        assert rt.version == "v3"
        assert rt.sdp_answer is None
    method, params = server.requests[0]
    assert method == "thread/realtime/start"
    assert params == {"threadId": THREAD_ID, "outputModality": "audio", "prompt": "be brief"}
    assert server.methods()[-1] == "thread/realtime/stop"
    assert not server.client._realtime_queues


@pytest.mark.parametrize("order", [[STARTED, DELTA, SDP], [SDP, DELTA, STARTED]])
async def test_webrtc_start_waits_for_the_sdp_answer(order: list[Notification]) -> None:
    server = FakeServer(order)
    transport = WebrtcThreadRealtimeStartTransport(sdp="v=0 offer")
    session = server.session.realtime(
        "audio",
        transport=transport,
        version="v3",
        client_managed_handoffs=True,
        delegation_ack_filler=True,
        initial_items=[ThreadRealtimeInitialItem(role="developer", text="context")],
        realtime_start_instructions="start",
    )
    async with session as rt:
        assert rt.sdp_answer == "v=0 answer"
        assert rt.realtime_session_id == "rt-1"
        # The transcript delta that arrived while starting is yielded first.
        event = await anext(rt)
        assert isinstance(event, ThreadRealtimeTranscriptDeltaMessage)
        assert event.params.delta == "hi"
    params = server.requests[0][1]
    assert params["transport"] == {"type": "webrtc", "sdp": "v=0 offer"}
    assert "voice" not in params
    assert params["version"] == "v3"
    assert params["clientManagedHandoffs"] is True
    assert params["delegationAckFiller"] is True
    assert params["initialItems"] == [{"role": "developer", "text": "context"}]
    assert params["realtimeStartInstructions"] == "start"


async def test_error_while_starting_raises_and_stops() -> None:
    error = ("thread/realtime/error", {"threadId": THREAD_ID, "message": "usage limit reached"})
    server = FakeServer([error])
    with pytest.raises(RealtimeError, match="usage limit reached") as info:
        async with server.session.realtime("audio"):
            pytest.fail("the session must not start")
    assert info.value.thread_id == THREAD_ID
    assert server.methods() == ["thread/realtime/start", "thread/realtime/stop"]
    assert not server.client._realtime_queues


async def test_close_while_starting_raises() -> None:
    server = FakeServer([CLOSED])
    with pytest.raises(RealtimeError, match="closed while starting: stopped"):
        async with server.session.realtime("audio"):
            pass


async def test_start_timeout_stops_the_session() -> None:
    server = FakeServer([STARTED])  # started, but the SDP answer never comes
    transport = WebrtcThreadRealtimeStartTransport(sdp="v=0 offer")
    with pytest.raises(TimeoutError):
        async with server.session.realtime("audio", transport=transport, start_timeout=0.05):
            pass
    assert server.methods() == ["thread/realtime/start", "thread/realtime/stop"]
    assert not server.client._realtime_queues


async def test_transport_close_while_starting_raises() -> None:
    server = FakeServer([])
    session = server.session.realtime("audio")
    task = asyncio.create_task(session.__aenter__())
    await asyncio.sleep(0)
    server.client._handle_close(RuntimeError("gone"))
    with pytest.raises(RealtimeError, match="transport closed"):
        await task


async def test_append_requests_and_listing() -> None:
    server = FakeServer([STARTED])
    async with server.session.realtime("audio") as rt:
        await rt.send_text("note", role="developer")
        await rt.send_speech("say this")
        voices = await rt.list_voices()
    assert voices.default_v1 == "cove"
    listing = await server.session.realtime_list(limit=10, order="position")
    assert listing.snapshot_end == 0
    requests = dict(server.requests)
    assert requests["thread/realtime/appendText"] == {
        "threadId": THREAD_ID,
        "text": "note",
        "role": "developer",
    }
    assert requests["thread/realtime/appendSpeech"] == {"threadId": THREAD_ID, "text": "say this"}
    assert requests["thread/realtime/list"] == {
        "threadId": THREAD_ID,
        "limit": 10,
        "order": "position",
    }
    assert (await server.client.realtime_list_voices()).v3 == ["cove"]


async def test_exit_does_not_wait_forever_for_the_closed_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A stop the server can't complete (or a second stop while closing) sends no
    # thread/realtime/closed: leaving the context must still return.
    from codexed.client import realtime

    monkeypatch.setattr(realtime, "STOP_TIMEOUT", 0.05)
    error = ("thread/realtime/error", {"threadId": THREAD_ID, "message": "stop failed"})
    server = FakeServer([STARTED], on_stop=[error])
    async with asyncio.timeout(2):
        async with server.session.realtime("audio"):
            pass
    assert server.methods() == ["thread/realtime/start", "thread/realtime/stop"]
    assert f"realtime:{THREAD_ID}" not in server.client._realtime_queues


async def consume(rt: RealtimeSession) -> list[str]:
    return [event.method.removeprefix("thread/realtime/") async for event in rt]


@pytest.mark.parametrize("last_events", [0, 1, 2])
async def test_leaving_ends_a_task_that_receives(last_events: int) -> None:
    """The receiver gets everything, whichever side an event would have woken up first."""
    server = FakeServer([STARTED], on_stop=[*[DELTA] * last_events, CLOSED])
    async with asyncio.timeout(2):  # less than STOP_TIMEOUT
        async with server.session.realtime("audio") as rt:
            receiver = asyncio.create_task(consume(rt))
            await asyncio.sleep(0)
        assert await receiver == [*["transcript/delta"] * last_events, "closed"]


async def test_leaving_ends_a_task_that_receives_without_a_closed_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codexed.client import realtime

    monkeypatch.setattr(realtime, "STOP_TIMEOUT", 0.05)
    server = FakeServer([STARTED], on_stop=[DELTA])
    async with asyncio.timeout(2):
        async with server.session.realtime("audio") as rt:
            receiver = asyncio.create_task(consume(rt))
            await asyncio.sleep(0)
        assert await receiver == ["transcript/delta"]


async def test_second_realtime_session_is_rejected_without_disturbing_the_first() -> None:
    server = FakeServer([STARTED])
    async with server.session.realtime("audio") as first:
        with pytest.raises(RealtimeError, match="already open") as info:
            async with server.session.realtime("audio"):
                pytest.fail("second session must not start while first is open")
        assert info.value.thread_id == THREAD_ID
        # Second start was rejected client-side; the first session still gets its events.
        assert server.methods() == ["thread/realtime/start"]
        await server.client._handle_notification(*DELTA)
        event = await asyncio.wait_for(anext(first), 2)
        assert isinstance(event, ThreadRealtimeTranscriptDeltaMessage)
        assert event.params.delta == "hi"
    assert not server.client._realtime_queues


async def test_new_realtime_session_after_closed_is_not_removed_by_old_exit() -> None:
    server = FakeServer([STARTED])
    first = await server.session.realtime("audio").__aenter__()
    await server.client._handle_notification(*CLOSED)
    closed_event = await asyncio.wait_for(anext(first), 2)
    assert closed_event.method == "thread/realtime/closed"

    # A new session starts on the same thread before the old context exits.
    async with server.session.realtime("audio") as second:
        await first.__aexit__(None, None, None)
        await server.client._handle_notification(*DELTA)
        event = await asyncio.wait_for(anext(second), 2)
        assert isinstance(event, ThreadRealtimeTranscriptDeltaMessage)
        assert event.params.delta == "hi"
    assert not server.client._realtime_queues
