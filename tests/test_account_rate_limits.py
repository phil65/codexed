"""Rate limits from account/rateLimits/updated, and events outside turns."""

from typing import Any

from codexed import CodexClient
from codexed.models import AccountRateLimitsUpdatedMessage


SNAPSHOT = {
    "limitId": "codex",
    "planType": "pro",
    "primary": {"usedPercent": 42, "windowDurationMins": 300, "resetsAt": 1795170000},
    "secondary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 1795700000},
}


async def test_rate_limit_updates_are_recorded_and_passed_to_listeners() -> None:
    client = CodexClient()
    received: list[Any] = []
    client.add_event_listener(received.append)
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": SNAPSHOT})
    snapshot = client.account.rate_limits
    assert snapshot is not None
    assert snapshot.primary is not None
    assert (snapshot.primary.used_percent, snapshot.plan_type) == (42, "pro")
    (event,) = received
    assert isinstance(event, AccountRateLimitsUpdatedMessage)
    client.remove_event_listener(received.append)
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": SNAPSHOT})
    assert len(received) == 1


async def test_async_listener_and_failing_listener() -> None:
    client = CodexClient()
    received: list[Any] = []

    def broken(_event: Any) -> None:
        raise RuntimeError("boom")

    async def collect(event: Any) -> None:
        received.append(event)

    client.add_event_listener(broken)
    client.add_event_listener(collect)
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": SNAPSHOT})
    assert len(received) == 1  # A failing listener does not stop the others


async def test_sparse_updates_are_merged_into_the_snapshot() -> None:
    """Upstream: a sparse rolling update; values it leaves out or sends as null are kept."""
    client = CodexClient()
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": SNAPSHOT})
    sparse = {"limitId": "codex", "planType": None, "primary": {"usedPercent": 50}}
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": sparse})
    snapshot = client.account.rate_limits
    assert snapshot is not None
    assert snapshot.plan_type == "pro"  # null in the update: kept
    assert snapshot.secondary is not None  # absent: kept
    assert snapshot.secondary.used_percent == SNAPSHOT["secondary"]["usedPercent"]
    assert snapshot.primary is not None  # merged within the window
    assert (snapshot.primary.used_percent, snapshot.primary.window_duration_mins) == (50, 300)


async def test_buckets_are_kept_per_limit_id() -> None:
    client = CodexClient()
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": SNAPSHOT})
    other = {"limitId": "codex_mini", "primary": {"usedPercent": 3, "windowDurationMins": 300}}
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": other})
    buckets = client.account.rate_limits_by_limit_id
    assert set(buckets) == {"codex", "codex_mini"}
    # The single-bucket view stays on its bucket
    snapshot = client.account.rate_limits
    assert snapshot is not None
    assert snapshot.limit_id == "codex"
    assert snapshot.primary is not None
    assert snapshot.primary.used_percent == SNAPSHOT["primary"]["usedPercent"]


async def test_read_fills_the_buckets_and_updates_merge_into_them(monkeypatch: Any) -> None:
    client = CodexClient()
    mini = {"limitId": "codex_mini", "primary": {"usedPercent": 3, "windowDurationMins": 300}}
    result = {
        "rateLimits": SNAPSHOT,
        "rateLimitsByLimitId": {"codex": SNAPSHOT, "codex_mini": mini},
    }

    async def send_request(method: str, params: Any = None) -> Any:
        assert method == "account/rateLimits/read"
        return result

    monkeypatch.setattr(client.dispatch, "send_request", send_request)
    await client.account.rate_limits_read()
    assert set(client.account.rate_limits_by_limit_id) == {"codex", "codex_mini"}
    sparse = {"limitId": "codex_mini", "primary": {"usedPercent": 9}}
    await client._handle_notification("account/rateLimits/updated", {"rateLimits": sparse})
    bucket = client.account.rate_limits_by_limit_id["codex_mini"]
    assert bucket.primary is not None
    assert (bucket.primary.used_percent, bucket.primary.window_duration_mins) == (9, 300)


async def test_read_for_a_thread_provider_leaves_the_default_snapshot(monkeypatch: Any) -> None:
    client = CodexClient()
    gateway = {"limitId": "gateway", "primary": None, "secondary": None}
    results = [{"rateLimits": SNAPSHOT}, {"rateLimits": gateway}]
    sent: list[dict[str, Any]] = []

    async def send_request(method: str, params: Any = None) -> Any:
        assert method == "account/rateLimits/read"
        sent.append(params.model_dump(by_alias=True, exclude_none=True))
        return results.pop(0)

    monkeypatch.setattr(client.dispatch, "send_request", send_request)
    await client.account.rate_limits_read()
    response = await client.account.rate_limits_read(thread_id="thread-1")
    assert sent == [{}, {"threadId": "thread-1"}]
    assert response.rate_limits.limit_id == "gateway"
    assert client.account.rate_limits is not None
    assert client.account.rate_limits.limit_id == "codex"
    assert set(client.account.rate_limits_by_limit_id) == {"codex"}
