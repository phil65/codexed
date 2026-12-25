"""A stream or session cancelled before the response to its start request."""

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from codexed import CodexClient, CodexRequestError, Session
from codexed.models import ThreadResponse, UncommittedChangesReviewTarget


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from codexed.models import CodexEvent


THREAD_ID = "thread-1"
TURN = {"id": "turn-1", "items": [], "status": "inProgress"}


class FakeServer:
    """Records requests; the response to a start request waits for ``answer``."""

    def __init__(self, result: dict[str, Any] | Exception) -> None:
        self.client = CodexClient()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.answer = asyncio.Event()
        self.asked = asyncio.Event()
        self.result = result
        self.client.dispatch.send_request = self.send_request  # type: ignore[method-assign]
        response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
        self.session = Session(self.client, response)

    async def send_request(self, method: str, params: Any = None) -> dict[str, Any]:
        self.requests.append((method, params.model_dump(by_alias=True, exclude_none=True)))
        if not method.endswith("/start"):
            return {}
        self.asked.set()
        await self.answer.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def consume(stream: AsyncIterator[CodexEvent]) -> None:
    async for _ in stream:
        pass


async def cancel_then_answer(server: FakeServer, task: asyncio.Task[Any]) -> None:
    await server.asked.wait()
    task.cancel()
    await asyncio.sleep(0)  # the cancellation arrives before the response
    server.answer.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_turn_is_interrupted() -> None:
    server = FakeServer({"turn": TURN})
    task = asyncio.create_task(consume(server.session.turn_stream("hi")))
    await cancel_then_answer(server, task)
    assert [method for method, _ in server.requests] == ["turn/start", "turn/interrupt"]
    assert server.requests[-1][1] == {"threadId": THREAD_ID, "turnId": "turn-1"}
    assert server.client._turn_queues == {}
    assert server.client._pending_turn_starts == 0


async def test_review_is_interrupted() -> None:
    server = FakeServer({"turn": TURN, "reviewThreadId": "review-1"})
    stream = server.session.review_stream(UncommittedChangesReviewTarget())
    await cancel_then_answer(server, asyncio.create_task(consume(stream)))
    assert [method for method, _ in server.requests] == ["review/start", "turn/interrupt"]
    assert server.requests[-1][1] == {"threadId": "review-1", "turnId": ""}
    assert server.client._turn_queues == {}


async def test_a_rejected_turn_is_not_interrupted() -> None:
    server = FakeServer(CodexRequestError(-32600, "no"))
    task = asyncio.create_task(consume(server.session.turn_stream("hi")))
    await cancel_then_answer(server, task)
    assert [method for method, _ in server.requests] == ["turn/start"]


async def test_the_wait_for_the_response_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codexed.client.session.ABANDONED_TURN_INTERRUPT_TIMEOUT", 0)
    server = FakeServer({"turn": TURN})  # never answers
    task = asyncio.create_task(consume(server.session.turn_stream("hi")))
    await server.asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert server.client._pending_turn_starts == 0


async def test_realtime_session_is_stopped_when_cancelled_before_the_response() -> None:
    server = FakeServer({})
    task = asyncio.create_task(server.session.realtime("text").__aenter__())
    await cancel_then_answer(server, task)
    methods = [method for method, _ in server.requests]
    assert methods == ["thread/realtime/start", "thread/realtime/stop"]
    assert server.client._realtime_queues == {}


async def test_realtime_session_is_stopped_when_cancelled_while_starting() -> None:
    server = FakeServer({})
    server.answer.set()
    realtime = server.session.realtime("text")
    waiting = asyncio.Event()

    async def wait_started() -> None:
        waiting.set()
        await asyncio.Event().wait()

    realtime._wait_started = wait_started  # type: ignore[method-assign]
    task = asyncio.create_task(realtime.__aenter__())
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    methods = [method for method, _ in server.requests]
    assert methods == ["thread/realtime/start", "thread/realtime/stop"]
    assert server.client._realtime_queues == {}
