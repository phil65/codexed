"""JSON-RPC errors map to typed exceptions; overload errors are retryable."""

from typing import Any

import pytest

from codexed import (
    CodexRequestError,
    InternalRpcError,
    InvalidParamsError,
    InvalidRequestError,
    MethodNotFoundError,
    ParseError,
    RetryLimitExceededError,
    ServerBusyError,
    is_retryable_error,
)
from codexed.exceptions import map_jsonrpc_error


@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        (-32700, ParseError),
        (-32600, InvalidRequestError),
        (-32601, MethodNotFoundError),
        (-32602, InvalidParamsError),
        (-32603, InternalRpcError),
        (-32000, CodexRequestError),
        (1, CodexRequestError),
    ],
)
def test_standard_codes(code: int, error_type: type[CodexRequestError]) -> None:
    error = map_jsonrpc_error(code, "msg")
    assert type(error) is error_type
    assert not is_retryable_error(error)


@pytest.mark.parametrize(
    "data",
    [
        {"codexErrorInfo": "server_overloaded"},
        {"codex_error_info": {"kind": "SERVER_OVERLOADED"}},
        {"nested": [{"errorInfo": "server_overloaded"}]},
        "server_overloaded",
        {"codexErrorInfo": "serverOverloaded"},
        {"errorInfo": {"kind": "serverOverloaded"}},
        "serverOverloaded",
    ],
)
def test_overload_in_a_server_error_is_busy_and_retryable(data: Any) -> None:
    error = map_jsonrpc_error(-32000, "busy", data)
    assert isinstance(error, ServerBusyError)
    assert is_retryable_error(error)


def test_rejected_by_the_full_request_queue_is_busy_and_retryable() -> None:
    """Codex sends this error without data."""
    error = map_jsonrpc_error(-32001, "Server overloaded; retry later.")
    assert type(error) is ServerBusyError
    assert is_retryable_error(error)


def test_retry_limit() -> None:
    overloaded = {"codexErrorInfo": "server_overloaded"}
    assert isinstance(
        map_jsonrpc_error(-32001, "Retry limit reached", overloaded), RetryLimitExceededError
    )
    assert isinstance(
        map_jsonrpc_error(-32050, "too many failed attempts"), RetryLimitExceededError
    )
    assert not is_retryable_error(ValueError("x"))
