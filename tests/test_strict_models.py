"""Strict models only when CODEXED_STRICT_MODELS=1, not whenever pytest is imported."""

import logging
import os
import subprocess
import sys
import typing

from pydantic import ValidationError
import pytest

from codexed.models import (
    McpServerStatusEntry,
    Thread,
    ThreadItem,
    ThreadItemDynamicToolCall,
    ThreadItemImageGeneration,
    ThreadItemMcpToolCall,
    Turn,
    TurnData,
    v2_protocol as vp,
)


def _is_dev(env: dict[str, str]) -> str:
    code = "import pytest, codexed.models.base as b; print(b.IS_DEV)"
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def test_pytest_import_alone_does_not_make_models_strict() -> None:
    env = {k: v for k, v in os.environ.items() if k != "CODEXED_STRICT_MODELS"}
    assert _is_dev(env) == "False"
    assert _is_dev({**env, "CODEXED_STRICT_MODELS": "1"}) == "True"


def test_mcp_and_dynamic_tool_calls_accept_non_object_arguments() -> None:
    mcp_item = ThreadItemMcpToolCall.model_validate({
        "type": "mcpToolCall",
        "id": "c1",
        "server": "t",
        "tool": "write",
        "status": "completed",
        "arguments": [1, 2],
    })
    assert mcp_item.arguments == [1, 2]
    assert mcp_item.inferred_arguments is None

    dyn_item = ThreadItemDynamicToolCall.model_validate({
        "type": "dynamicToolCall",
        "id": "c2",
        "tool": "calc",
        "status": "completed",
        "arguments": "raw",
    })
    assert dyn_item.arguments == "raw"
    assert dyn_item.inferred_arguments is None


def test_image_generation_accepts_file_id_without_result() -> None:
    item = ThreadItemImageGeneration.model_validate({
        "type": "imageGeneration",
        "id": "img-1",
        "status": "completed",
        "fileId": "file-123",
        "imageMetadata": {"width": 512},
    })
    assert item.file_id == "file-123"
    assert item.result is None
    assert item.image_metadata == {"width": 512}


def test_thread_item_union_uses_type_discriminator() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Turn.model_validate({
            "id": "t1",
            "status": "completed",
            "items": [{"type": "agentMessage", "id": "m1"}],
        })
    # Discriminated union reports only the missing field on agentMessage, not all 19 variants.
    assert exc_info.value.error_count() == 1
    assert exc_info.value.errors()[0]["loc"][-1] == "text"


def test_turn_skips_invalid_items_in_non_strict_mode(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from codexed.models import misc

    payload = {
        "id": "t1",
        "status": "completed",
        "items": [
            {"type": "agentMessage", "id": "m1", "text": "hello"},
            {"type": "futureUnknownItem", "id": "u1", "foo": 1},
        ],
    }
    # Strict mode still raises.
    with pytest.raises(ValidationError):
        Turn.model_validate(payload)

    # Non-strict mode skips the invalid item with a warning and keeps the rest.
    monkeypatch.setattr(misc, "IS_DEV", False)
    with caplog.at_level(logging.WARNING, logger="codexed"):
        turn = Turn.model_validate(payload)
        turn_data = TurnData.model_validate(payload)
    assert len(turn.items) == 1
    assert turn.items[0].id == "m1"
    assert len(turn_data.items) == 1
    assert any("futureUnknownItem" in r.getMessage() for r in caplog.records)


def test_hand_written_models_cover_generated_protocol_fields() -> None:
    """Catch schema drift between hand-written overrides and v2_protocol.py."""
    pairs = [
        (Thread, vp.Thread),
        (Turn, vp.Turn),
        (TurnData, vp.Turn),
        (McpServerStatusEntry, vp.McpServerStatus),
    ]
    for hand, gen in pairs:
        hand_fields = {f.alias or k for k, f in hand.model_fields.items()}
        gen_fields = {f.alias or k for k, f in gen.model_fields.items()}
        missing = sorted(gen_fields - hand_fields)
        assert not missing, f"{hand.__name__} missing fields from {gen.__name__}: {missing}"

    # Check every ThreadItem variant too.
    gen_val = getattr(vp.ThreadItem, "__value__", vp.ThreadItem)
    while typing.get_origin(gen_val) is typing.Annotated:
        gen_val = typing.get_args(gen_val)[0]
    gen_by_type: dict[str, set[str]] = {}
    for cls in typing.get_args(gen_val):
        tag = typing.get_args(cls.model_fields["type"].annotation)[0]
        gen_by_type.setdefault(tag, set()).update(f.alias or k for k, f in cls.model_fields.items())

    hand_val = ThreadItem
    while typing.get_origin(hand_val) is typing.Annotated:
        hand_val = typing.get_args(hand_val)[0]
    for cls in typing.get_args(hand_val):
        tag = typing.get_args(cls.model_fields["type"].annotation)[0]
        hand_fields = {f.alias or k for k, f in cls.model_fields.items()}
        missing = sorted(gen_by_type.get(tag, set()) - hand_fields)
        assert not missing, f"{cls.__name__} missing fields from protocol {tag!r}: {missing}"

    # TurnData.error accepts a TurnError object (what Codex sends on failed turns).
    td = TurnData.model_validate({
        "id": "t1",
        "status": "failed",
        "clientTurnId": "c1",
        "error": {"message": "boom"},
    })
    assert td.client_turn_id == "c1"
    assert td.error is not None

    # McpServerStatusEntry preserves startup errors and runtime status.
    entry = McpServerStatusEntry.model_validate({
        "name": "broken",
        "toolsError": "MCP startup failed: No such file or directory",
        "runtimeStatus": "failed",
    })
    assert entry.tools_error == "MCP startup failed: No such file or directory"
    assert entry.runtime_status == "failed"
