"""Session turn streaming reacts to completion, error and token-usage events."""

import asyncio
import logging
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter
import pytest

from codexed import CodexClient, Session, TurnFailedError
from codexed.client.session import _to_strict_json_schema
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


@pytest.mark.parametrize("both_starts_pending", [False, True])
async def test_stream_that_joins_a_turn_gets_events_read_with_its_start_response(
    both_starts_pending: bool,
) -> None:
    """The response and the end of the shared turn can come in one read."""
    client = CodexClient()
    received: list[Any] = []
    client.add_event_listener(received.append)
    starts: list[asyncio.Future[dict[str, Any]]] = []

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        starts.append(asyncio.get_running_loop().create_future())
        return await starts[-1]

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    session = Session(client, response)
    started = {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}

    async def run() -> list[str]:
        return [event.method async for event in session.turn_stream("q")]

    first = asyncio.create_task(run())
    while len(starts) < 1:
        await asyncio.sleep(0)
    if not both_starts_pending:
        starts[0].set_result(started)
        while not client._turn_queues:
            await asyncio.sleep(0)
    second = asyncio.create_task(run())
    while len(starts) < 2:  # noqa: PLR2004
        await asyncio.sleep(0)
    if both_starts_pending:
        starts[0].set_result(started)
    starts[1].set_result(started)
    await client._handle_notification(*completed("done"))
    results = await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert results == [["turn/completed"], ["turn/completed"]]
    assert received == []
    assert client._turn_buffer == []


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


async def test_structured_output_schema_is_strict() -> None:
    class Entry(BaseModel):
        path: str
        tag: str | None = None

    class FileList(BaseModel):
        files: list[Entry]
        primary: Entry = Field(description="Main entry")
        note: str | None = None
        default: str = "fallback"

    sent_schemas: list[dict[str, Any]] = []
    client = CodexClient()
    tasks: list[asyncio.Task[None]] = []

    async def send_request(method: str, params: Any) -> dict[str, Any]:
        assert method == "turn/start"
        dumped = params.model_dump(by_alias=True, exclude_none=True)
        sent_schemas.append(dumped["outputSchema"])

        async def emit() -> None:
            payload = (
                '{"files": [], "primary": {"path": "a.py", "tag": null},'
                ' "note": null, "default": "ok"}'
            )
            await client._handle_notification(*completed(payload))

        tasks.append(asyncio.get_running_loop().create_task(emit()))
        return {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    session = Session(client, response)

    result = await asyncio.wait_for(session.turn_stream_structured("list", FileList), 5)
    assert result.default == "ok"

    (schema,) = sent_schemas
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"files", "primary", "note", "default"}
    assert "default" in schema["properties"]
    assert "default" not in schema["properties"]["default"]
    assert "default" not in schema["properties"]["note"]
    # Described $ref field is inlined so no sibling keys sit next to $ref.
    primary_schema = schema["properties"]["primary"]
    assert "$ref" not in primary_schema
    assert primary_schema["description"] == "Main entry"
    assert primary_schema["additionalProperties"] is False
    assert set(primary_schema["required"]) == {"path", "tag"}
    # Nested $defs object is also strict.
    entry_def = schema["$defs"]["Entry"]
    assert entry_def["additionalProperties"] is False
    assert set(entry_def["required"]) == {"path", "tag"}
    assert "default" not in entry_def["properties"]["tag"]


async def test_output_schema_dict_is_passed_through_unchanged() -> None:
    raw_schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    sent: list[dict[str, Any]] = []
    client = CodexClient()
    tasks: list[asyncio.Task[None]] = []

    async def send_request(method: str, params: Any) -> dict[str, Any]:
        sent.append(params.model_dump(by_alias=True, exclude_none=True))
        tasks.append(
            asyncio.get_running_loop().create_task(
                client._handle_notification(*completed('{"a": "x"}'))
            )
        )
        return {"turn": {"id": TURN_ID, "items": [], "status": "inProgress"}}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    session = Session(
        client, ThreadResponse.model_construct(thread=type("T", (), {"id": THREAD_ID})())
    )
    async for _ in session.turn_stream("q", output_schema=raw_schema):
        pass
    assert sent[0]["outputSchema"] == raw_schema


async def test_strict_schema_of_a_recursive_model_has_no_ref_with_siblings() -> None:
    class Node(BaseModel):
        name: str
        parent: Node = Field(description="Where it is")

    schema = _to_strict_json_schema(TypeAdapter(Node).json_schema())
    parent = schema["properties"]["parent"]
    assert parent["description"] == "Where it is"
    assert parent["properties"]["parent"] == {"$ref": "#/$defs/Node"}


async def test_strict_schema_of_a_discriminated_union_and_a_set() -> None:
    """Strict mode has neither `oneOf` nor `uniqueItems`."""

    class Cat(BaseModel):
        kind: Literal["cat"]
        lives: int = 9

    class Dog(BaseModel):
        kind: Literal["dog"]

    class Owner(BaseModel):
        pet: Annotated[Cat | Dog, Field(discriminator="kind", description="The pet")]
        others: list[Annotated[Cat | Dog, Field(discriminator="kind")]]
        tags: set[str]

    schema = _to_strict_json_schema(TypeAdapter(Owner).json_schema())
    either = [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}]
    properties = schema["properties"]
    assert properties["pet"] == {"anyOf": either, "description": "The pet", "title": "Pet"}
    assert properties["others"]["items"] == {"anyOf": either}
    assert properties["tags"] == {"type": "array", "items": {"type": "string"}, "title": "Tags"}
    assert schema["$defs"]["Cat"]["required"] == ["kind", "lives"]


async def test_output_schema_with_arbitrary_mapping_raises_value_error() -> None:
    class WithDict(BaseModel):
        extra: dict[str, int]

    session = make_session([])
    with pytest.raises(ValueError, match="additionalProperties"):
        await asyncio.wait_for(session.turn_stream_structured("q", WithDict), 1)


async def test_turn_stream_structured_raises_turn_failed_error_on_interrupted_turn() -> None:
    interrupted = (
        "turn/completed",
        {"threadId": THREAD_ID, "turn": {"id": TURN_ID, "items": [], "status": "interrupted"}},
    )
    session = make_session([interrupted])
    with pytest.raises(TurnFailedError, match="interrupted") as exc_info:
        await asyncio.wait_for(session.turn_stream_structured("q", Answer), 5)
    assert exc_info.value.turn_id == TURN_ID


async def test_turn_stream_structured_raises_turn_failed_error_on_failed_turn() -> None:
    failed = (
        "turn/completed",
        {
            "threadId": THREAD_ID,
            "turn": {
                "id": TURN_ID,
                "items": [],
                "status": "failed",
                "error": {"message": "context window exceeded"},
            },
        },
    )
    session = make_session([failed])
    with pytest.raises(TurnFailedError, match="context window exceeded") as exc_info:
        await asyncio.wait_for(session.turn_stream_structured("q", Answer), 5)
    assert exc_info.value.turn_id == TURN_ID
