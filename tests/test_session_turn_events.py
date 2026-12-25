"""Session turn streaming reacts to completion, error and token-usage events."""

import asyncio
import logging
from typing import Any

from pydantic import BaseModel
import pytest

from codexed import CodexClient, Session, TurnFailedError
from codexed.models import ThreadResponse


THREAD_ID = "thread-1"
TURN_ID = "turn-1"
USAGE = {"totalTokens": 3, "inputTokens": 2, "cachedInputTokens": 0}
USAGE |= {"outputTokens": 1, "reasoningOutputTokens": 0}


class Answer(BaseModel):
    value: int


def make_session(notifications: list[tuple[str, dict[str, Any]]]) -> Session:
    client = CodexClient()
    tasks: list[asyncio.Task[None]] = []

    async def send_request(method: str, _params: Any) -> dict[str, Any]:
        assert method == "turn/start"

        async def emit() -> None:
            for name, params in notifications:
                await client._handle_notification(name, params)

        tasks.append(asyncio.get_running_loop().create_task(emit()))
        return {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    return Session(client, response)


def completed(text: str) -> tuple[str, dict[str, Any]]:
    item = {"type": "agentMessage", "id": "m1", "text": text, "phase": "final_answer"}
    turn = {"id": TURN_ID, "items": [item], "status": "completed"}
    return "turn/completed", {"threadId": THREAD_ID, "turn": turn}


async def test_turn_stream_structured_parses_final_answer() -> None:
    session = make_session([completed('{"value": 42}')])
    result = await asyncio.wait_for(session.turn_stream_structured("q", Answer), 5)
    assert result.value == 42  # noqa: PLR2004


async def consume(session: Session) -> None:
    async def run() -> None:
        async for _ in session.turn_stream("q"):
            pass

    await asyncio.wait_for(run(), 5)


async def test_turn_stream_raises_on_error_event() -> None:
    error = {"message": "boom"}
    params = {"threadId": THREAD_ID, "turnId": TURN_ID, "error": error, "willRetry": False}
    session = make_session([("error", params)])
    with pytest.raises(TurnFailedError, match="boom"):
        await consume(session)


def _retry_error() -> tuple[str, dict[str, Any]]:
    error = {"message": "stream disconnected, reconnecting 1/5"}
    params = {"threadId": THREAD_ID, "turnId": TURN_ID, "error": error, "willRetry": True}
    return "error", params


async def test_turn_stream_continues_after_an_error_that_will_be_retried() -> None:
    # willRetry: a stream error Codex retries itself; the turn goes on.
    session = make_session([_retry_error(), completed("done")])

    async def run() -> list[str]:
        return [event.method async for event in session.turn_stream("q")]

    assert await asyncio.wait_for(run(), 5) == ["error", "turn/completed"]


async def test_structured_turn_continues_after_an_error_that_will_be_retried() -> None:
    session = make_session([_retry_error(), completed('{"value": 7}')])
    result = await asyncio.wait_for(session.turn_stream_structured("q", Answer), 5)
    assert result.value == 7  # noqa: PLR2004


async def test_turn_stream_records_token_usage() -> None:
    usage = {"total": USAGE, "last": USAGE, "modelContextWindow": 1000}
    params = {"threadId": THREAD_ID, "turnId": TURN_ID, "tokenUsage": usage}
    session = make_session([("thread/tokenUsage/updated", params), completed("done")])
    await consume(session)
    assert session.usage is not None
    assert session.usage.total.total_tokens == 3  # noqa: PLR2004


async def test_sample_and_search_stream_notifications_reach_the_listeners() -> None:
    client = CodexClient()
    received: list[Any] = []
    client.add_event_listener(received.append)
    await client._handle_notification("thread/sample/textDelta", {"requestId": 7, "delta": "Hel"})
    await client._handle_notification("thread/search/partial", {"requestId": 8, "data": []})
    assert [type(e).__name__ for e in received] == [
        "ThreadSampleTextDeltaMessage",
        "ThreadSearchPartialMessage",
    ]


async def test_invalid_notifications_warn_once_per_method(caplog: pytest.LogCaptureFixture) -> None:
    client = CodexClient()
    received: list[Any] = []
    client.add_event_listener(received.append)
    invalid = {"jsonrpc": "2.0", "method": "thread/sample/textDelta", "params": {"delta": "x"}}
    valid = {"method": "thread/sample/textDelta", "params": {"requestId": 7, "delta": "Hi"}}
    with caplog.at_level(logging.DEBUG, logger="codexed"):
        await client.dispatch._process_message(invalid)
        await client.dispatch._process_message(invalid)
        await client.dispatch._process_message({"method": "thread/unknownThing", "params": {}})
        await client.dispatch._process_message(valid)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage().split(" notification")[0] for r in warnings] == [
        "Dropping thread/sample/textDelta",
        "Dropping thread/unknownThing",
    ]
    assert "params.requestId: Field required." in warnings[0].getMessage()
    assert "unknown notification method." in warnings[1].getMessage()
    assert all(r.exc_info is None for r in caplog.records)
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and "Dropping" in r.msg]
    assert len(debug) == 1
    assert [type(e).__name__ for e in received] == ["ThreadSampleTextDeltaMessage"]


async def test_second_turn_stream_on_same_turn_does_not_strand_the_first() -> None:
    """A steering turn/start returns the running turn id: both streams must finish."""
    client = CodexClient()
    interrupts: list[dict[str, Any]] = []
    started_count = 0

    second_started = asyncio.Event()

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        nonlocal started_count
        if method == "turn/start":
            started_count += 1
            if started_count == 2:  # noqa: PLR2004
                second_started.set()
            return {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}
        if method == "turn/interrupt":
            interrupts.append(params.model_dump(by_alias=True, exclude_none=True))
            return {}
        return {}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    session = Session(client, response)

    first: list[str] = []
    second: list[str] = []
    first_ready = asyncio.Event()
    second_ready = asyncio.Event()

    async def consume_stream(prompt: str, out: list[str], ready: asyncio.Event) -> None:
        async for event in session.turn_stream(prompt):
            out.append(event.method)
            if event.method == "turn/started":
                ready.set()

    task_a = asyncio.create_task(consume_stream("one", first, first_ready))
    while f"{THREAD_ID}:{TURN_ID}" not in client._turn_queues:
        await asyncio.sleep(0)
    await client._handle_notification(
        "turn/started",
        {"threadId": THREAD_ID, "turn": {"id": TURN_ID, "items": [], "status": "inProgress"}},
    )
    await asyncio.wait_for(first_ready.wait(), 2)

    task_b = asyncio.create_task(consume_stream("two", second, second_ready))
    await asyncio.wait_for(second_started.wait(), 2)
    while len(client._turn_queues.get(f"{THREAD_ID}:{TURN_ID}", [])) < 2:  # noqa: PLR2004
        await asyncio.sleep(0)
    assert started_count == 2  # noqa: PLR2004

    await client._handle_notification(*completed("done"))
    await asyncio.wait_for(asyncio.gather(task_a, task_b), 2)
    assert first == ["turn/started", "turn/completed"]
    assert second == ["turn/completed"]
    assert interrupts == []
    assert client._turn_queues == {}


async def test_cancelling_second_stream_does_not_interrupt_shared_turn() -> None:
    """Cancelling one of two streams watching the same turn leaves the turn running."""
    client = CodexClient()
    interrupts: list[dict[str, Any]] = []

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        if method == "turn/start":
            return {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}
        if method == "turn/interrupt":
            interrupts.append(params.model_dump(by_alias=True, exclude_none=True))
            return {}
        return {}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    session = Session(client, response)

    task_a = asyncio.create_task(consume(session))
    while len(client._turn_queues.get(f"{THREAD_ID}:{TURN_ID}", [])) < 1:
        await asyncio.sleep(0)

    async def read_second() -> list[str]:
        return [event.method async for event in session.turn_stream("two")]

    task_b = asyncio.create_task(read_second())
    while len(client._turn_queues.get(f"{THREAD_ID}:{TURN_ID}", [])) < 2:  # noqa: PLR2004
        await asyncio.sleep(0)
    task_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_b
    assert interrupts == []

    # First stream still receives completion.
    await client._handle_notification(*completed("done"))
    await asyncio.wait_for(task_a, 2)
    assert interrupts == []
    assert client._turn_queues == {}


async def test_invalid_turn_completed_ends_stream_with_error() -> None:
    """A turn/completed that fails validation must end turn_stream instead of hanging."""
    bad_item = {"type": "agentMessage", "id": "m1", "text": "hi", "phase": "brand_new_phase"}
    bad_completed = (
        "turn/completed",
        {
            "threadId": THREAD_ID,
            "turn": {"id": TURN_ID, "items": [bad_item], "status": "completed"},
        },
    )
    session = make_session([bad_completed])
    with pytest.raises(TurnFailedError, match=r"turn/completed"):
        await asyncio.wait_for(consume(session), 2)


async def test_invalid_final_error_notification_ends_stream_with_error() -> None:
    """A final error notification that fails validation must end turn_stream instead of hanging."""
    bad_error = (
        "error",
        {"threadId": THREAD_ID, "turnId": TURN_ID, "willRetry": False, "error": "not-an-object"},
    )
    session = make_session([bad_error])
    with pytest.raises(TurnFailedError, match=r"error"):
        await asyncio.wait_for(consume(session), 2)
