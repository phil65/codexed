"""Request wrappers: method names, sent params and parsed responses."""

import asyncio
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
import pytest

from codexed import CodexClient
from codexed.client.session import Session
from codexed.models import (
    ConfigEdit,
    FunctionCallResponseItem,
    GuardianRootEvidence,
    GuardianRootEvidenceMessageUser,
    TextUserInput,
    ThreadForkParams,
    ThreadItemAgentMessage,
    ThreadItemFunctionCallOutput,
    ThreadResponse,
    Turn,
)
from codexed.models.events import codex_event_adapter


if TYPE_CHECKING:
    from pydantic import BaseModel


def fake_client(responses: dict[str, Any]) -> tuple[CodexClient, list[tuple[str, dict[str, Any]]]]:
    client = CodexClient()
    sent: list[tuple[str, dict[str, Any]]] = []

    async def send_request(method: str, params: BaseModel | None = None, **_: Any) -> Any:
        dumped = params.model_dump(by_alias=True, exclude_none=True) if params else {}
        sent.append((method, dumped))
        return responses.get(method, {})

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    return client, sent


async def test_voice_settings_read_and_write() -> None:
    voices = {"selected": "juniper", "voices": [{"voice": "juniper", "name": "Juniper"}]}
    client, sent = fake_client({"account/voiceSettings/read": voices})
    settings = await client.account.voice_settings_read()
    assert settings.selected == "juniper"
    assert [(v.voice, v.name) for v in settings.voices] == [("juniper", "Juniper")]
    await client.account.voice_settings_write("cove")
    assert sent == [
        ("account/voiceSettings/read", {}),
        ("account/voiceSettings/write", {"voice": "cove"}),
    ]


async def test_mcp_server_status_list_filters_by_connector() -> None:
    client, sent = fake_client({"mcpServerStatus/list": {"data": []}})
    response = await client.mcp_server_status_list(connector_id="conn-1", limit=5)
    assert response.data == []
    assert sent == [("mcpServerStatus/list", {"connectorId": "conn-1", "limit": 5})]


def fake_session(client: CodexClient, thread_id: str = "thread-1") -> Session:
    response = ThreadResponse.model_construct(thread=type("T", (), {"id": thread_id})())
    return Session(client, response)


async def test_thread_delete_with_saved_side_chats() -> None:
    client, sent = fake_client({})
    client._active_threads.update({"thread-1", "side-1", "other"})
    await client.thread_delete("thread-1", saved_side_chat_ids=["side-1"])
    await fake_session(client, "other").delete()
    assert sent == [
        ("thread/delete", {"threadId": "thread-1", "savedSideChatIds": ["side-1"]}),
        ("thread/delete", {"threadId": "other"}),
    ]
    assert client._active_threads == set()


async def test_side_chat_fork_and_list_params() -> None:
    client, sent = fake_client({"thread/list": {"data": []}})
    response = await client.thread_list(attached_to_thread_id="thread-1")
    assert response.data == []
    with pytest.raises(ValidationError):  # empty fake response, only the params matter
        await fake_session(client).fork(attach_to_source=True, thread_source="tui_side_chat")
    assert sent[0] == ("thread/list", {"attachedToThreadId": "thread-1"})
    assert sent[1][0] == "thread/fork"
    assert sent[1][1]["attachToSource"] is True
    assert sent[1][1]["threadSource"] == "tui_side_chat"
    assert sent[1][1]["threadId"] == "thread-1"


async def test_guardian_review() -> None:
    review = {
        "assessment": {
            "outcome": "allow",
            "rationale": "read-only",
            "riskLevel": "low",
            "userAuthorization": "high",
        },
        "callId": "pending",
        "usedRootEvidence": True,
    }
    client, sent = fake_client({"thread/guardianReview": review})
    call = FunctionCallResponseItem(
        name="exec_command", call_id="pending", arguments='{"cmd":"git ls-files"}'
    )
    evidence = GuardianRootEvidence(
        messages=[GuardianRootEvidenceMessageUser(text="List the tracked files.")],
        missing_user_instructions=False,
        missing_assistant_context=True,
    )
    result = await fake_session(client).guardian_review(call, root_evidence=evidence)
    assert result.assessment.outcome == "allow"
    assert result.call_id == "pending"
    assert result.used_root_evidence is True
    assert sent == [
        (
            "thread/guardianReview",
            {
                "threadId": "thread-1",
                "toolCall": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "pending",
                    "arguments": '{"cmd":"git ls-files"}',
                },
                "rootEvidence": {
                    "messages": [{"role": "user", "text": "List the tracked files."}],
                    "missingUserInstructions": False,
                    "missingAssistantContext": True,
                },
            },
        )
    ]


def test_snake_case_protocol_objects_keep_their_wire_names() -> None:
    """Objects that are snake_case on the wire must not get camelCase aliases."""
    text = TextUserInput(text="hi", text_elements=[])
    assert text.model_dump(by_alias=True) == {"text": "hi", "text_elements": [], "type": "text"}
    params = ThreadForkParams(thread_id="t", attach_to_source=True)
    assert params.model_dump(by_alias=True, exclude_none=True) == {
        "threadId": "t",
        "attachToSource": True,
    }


async def test_mcp_tool_call_sends_and_reads_meta() -> None:
    response = {
        "content": [{"type": "text", "text": "ok"}],
        "isError": False,
        "_meta": {"progress": 1},
    }
    client, sent = fake_client({"mcpServer/tool/call": response})
    result = await fake_session(client).tool_call("srv", "echo", {"x": 1}, meta={"trace": "t1"})
    assert sent == [
        (
            "mcpServer/tool/call",
            {
                "_meta": {"trace": "t1"},
                "arguments": {"x": 1},
                "server": "srv",
                "threadId": "thread-1",
                "tool": "echo",
            },
        )
    ]
    assert result.meta == {"progress": 1}
    assert result.is_error is False


async def test_mcp_resource_read_keeps_meta_and_mime_type() -> None:
    contents = [{"uri": "file:///a", "mimeType": "text/plain", "text": "hi", "_meta": {"k": 1}}]
    client, _ = fake_client({"mcpServer/resource/read": {"contents": contents}})
    for read in (client.read_resource, fake_session(client).read_resource):
        [item] = await read("srv", "file:///a")
        assert item.meta == {"k": 1}
        assert item.mime_type == "text/plain"
        assert getattr(item, "text", None) == "hi"


async def test_cancelled_command_is_terminated() -> None:
    client = CodexClient()
    sent: list[tuple[str, Any]] = []
    running = asyncio.Event()

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        sent.append((method, params.process_id))
        if method == "command/exec" and params.command == ["slow"]:
            running.set()
            await asyncio.Event().wait()
        return {"exitCode": 0, "stdout": "", "stderr": ""}

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    assert (await client.command_exec(["fast"])).exit_code == 0
    task = asyncio.create_task(client.command_exec(["slow"]))
    await running.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    methods, process_ids = zip(*sent, strict=True)
    assert methods == ("command/exec", "command/exec", "command/exec/terminate")
    assert process_ids[1] == process_ids[2]
    assert process_ids[0] != process_ids[1]


def _turns_page() -> dict[str, Any]:
    user = {
        "type": "userMessage",
        "id": "u1",
        "content": [{"type": "text", "text": "hi", "text_elements": []}],
    }
    agent = {"type": "agentMessage", "id": "a1", "text": "hello"}
    turn = {"id": "turn-1", "status": "completed", "itemsView": "full", "items": [user, agent]}
    return {"data": [turn], "nextCursor": "next"}


async def test_thread_turns_list_reads_a_stored_thread_without_loading_it() -> None:
    client, sent = fake_client({"thread/turns/list": _turns_page()})
    page = await client.thread_turns_list(
        "thread-1", limit=50, items_view="full", sort_direction="asc"
    )
    assert sent == [
        (
            "thread/turns/list",
            {"threadId": "thread-1", "limit": 50, "itemsView": "full", "sortDirection": "asc"},
        )
    ]
    assert page.next_cursor == "next"
    # codexed's Turn, as everywhere else (not the generated protocol's)
    [turn] = page.data
    assert isinstance(turn, Turn)
    assert [type(item).__name__ for item in turn.items] == [
        "ThreadItemUserMessage",
        "ThreadItemAgentMessage",
    ]


async def test_session_list_turns_passes_the_items_view() -> None:
    client, sent = fake_client({"thread/turns/list": _turns_page()})
    page = await fake_session(client).list_turns(limit=10, items_view="full")
    assert sent == [
        ("thread/turns/list", {"threadId": "thread-1", "limit": 10, "itemsView": "full"})
    ]
    assert isinstance(page.data[0], Turn)


async def test_thread_read_needs_no_session() -> None:
    thread = {
        "id": "thread-1",
        "sessionId": "s1",
        "preview": "hi",
        "ephemeral": False,
        "modelProvider": "openai",
        "createdAt": 1,
        "updatedAt": 2,
        "status": {"type": "notLoaded"},
        "cwd": "/work",
        "cliVersion": "0.174.0",
        "source": "vscode",
        "projectId": None,
        "turns": [],
    }
    client, sent = fake_client({"thread/read": {"thread": thread}})
    response = await client.thread_read("thread-1")
    assert response.thread.id == "thread-1"
    assert sent == [("thread/read", {"threadId": "thread-1", "includeTurns": False})]


async def test_create_unique_directory() -> None:
    result = {"path": "/srv/runs/report-2", "subdirectoriesCreated": True}
    client, sent = fake_client({"fs/createUniqueDirectory": result})
    response = await client.fs.create_unique_directory(
        "/srv/runs/report", resolve_symlinks_through="/srv/runs", subdirectories=["data"]
    )
    assert (response.path, response.subdirectories_created) == ("/srv/runs/report-2", True)
    assert sent == [
        (
            "fs/createUniqueDirectory",
            {
                "path": "/srv/runs/report",
                "resolveSymlinksThrough": "/srv/runs",
                "subdirectories": ["data"],
            },
        )
    ]


async def test_voice_settings_read_with_spoken_language() -> None:
    client, sent = fake_client({"account/voiceSettings/read": {"selected": "cove", "voices": []}})
    await client.account.voice_settings_read(spoken_language="de")
    assert sent == [("account/voiceSettings/read", {"spokenLanguage": "de"})]


async def test_thread_start_resume_fork_pass_use_search_mcp() -> None:
    client, sent = fake_client({})
    with pytest.raises(ValidationError):  # empty fake responses, only the params matter
        await client.thread_start(use_search_mcp=True)
    with pytest.raises(ValidationError):
        await client.thread_resume("thread-1", use_search_mcp=False)
    with pytest.raises(ValidationError):
        await fake_session(client).fork(use_search_mcp=True)
    assert [(method, params.get("useSearchMcp")) for method, params in sent] == [
        ("thread/start", True),
        ("thread/resume", False),
        ("thread/fork", True),
    ]


async def test_thread_metadata_list_and_summary_turn_metadata() -> None:
    record = {"type": "steer", "contentIndex": 0, "input": {"type": "text", "text": "hi"}}
    entry = {"turnId": "turn-1", "firstSeenOrdinal": 3, "record": record}
    page = {"data": [entry], "nextCursor": "c2", "unavailableTurnIds": ["turn-0"]}
    turn = {
        "id": "turn-1",
        "status": "completed",
        "itemsView": "summary",
        "items": [],
        "clientTurnId": "mine-1",
        "metadata": {"data": [entry], "nextCursor": "c1"},
    }
    client, sent = fake_client({
        "thread/metadata/list": page,
        "thread/turns/list": {"data": [turn]},
    })
    response = await client.thread_metadata_list("thread-1", turn_id="turn-1", cursor="c1")
    assert sent == [
        ("thread/metadata/list", {"threadId": "thread-1", "turnId": "turn-1", "cursor": "c1"})
    ]
    assert response.unavailable_turn_ids == ["turn-0"]
    assert response.data[0].record.type == "steer"
    [listed] = (await client.thread_turns_list("thread-1", items_view="summary")).data
    assert listed.client_turn_id == "mine-1"
    assert listed.metadata is not None
    assert listed.metadata.next_cursor == "c1"


async def test_file_edit_metadata_and_items_revision() -> None:
    files = [{"path": "/w/a.py", "added": 2, "removed": None}]
    record = {"type": "fileEdits", "cwd": "/w", "files": files}
    entry = {"turnId": "turn-1", "firstSeenOrdinal": 1, "record": record}
    message = {
        "type": "agentMessage",
        "id": "i1",
        "text": "[a](a.py)",
        "fileEnvironment": {"environmentId": "local", "cwd": "/w", "workspaceRoots": ["/w"]},
    }
    output = {
        "type": "functionCallOutput",
        "id": "i2",
        "name": "job",
        "output": "done",
        "kind": "automation",
        "isSteer": True,
    }
    turn = {
        "id": "turn-1",
        "status": "completed",
        "items": [message, output],
        "metadata": {"data": [entry]},
    }
    client, _ = fake_client({"thread/turns/list": {"data": [turn], "itemsRevision": "r1"}})
    page = await client.thread_turns_list("thread-1", items_view="summary")
    assert page.items_revision == "r1"
    [listed] = page.data
    assert listed.metadata is not None
    assert listed.metadata.data[0].record.type == "fileEdits"
    said, delivered = listed.items
    assert isinstance(said, ThreadItemAgentMessage)
    assert said.file_environment is not None
    assert said.file_environment.workspace_roots == ["/w"]
    assert isinstance(delivered, ThreadItemFunctionCallOutput)
    assert (delivered.kind, delivered.is_steer) == ("automation", True)


async def test_params_of_codex_0_180() -> None:
    client, sent = fake_client({"experimentalFeature/list": {"data": []}})
    with pytest.raises(ValidationError):  # empty fake responses, only the params matter
        await client.thread_start(isolated_dynamic_tools=True)
    with pytest.raises(ValidationError):
        await client.config_read(exclude_origins=True)
    await client.experimental_feature_list(names=["memories"])
    [(_, start), (_, config), features] = sent
    assert start["isolatedDynamicTools"] is True
    assert config == {"includeLayers": False, "excludeOrigins": True}
    assert features == ("experimentalFeature/list", {"names": ["memories"]})


async def test_warning_requests_are_deprecated_but_still_sent() -> None:
    client, sent = fake_client({})
    session = fake_session(client)
    with pytest.warns(DeprecationWarning, match="server->client notification"):
        await client.warning("global")
    with pytest.warns(DeprecationWarning, match="server->client notification"):
        await session.warning("thread")
    with pytest.warns(DeprecationWarning, match="server->client notifications"):
        await session.guardian_warning("guardian")
    assert sent == [
        ("warning", {"message": "global"}),
        ("warning", {"message": "thread", "threadId": "thread-1"}),
        ("warning", {"message": "guardian", "threadId": "thread-1"}),
    ]


async def test_skills_remote_requests_are_deprecated_but_still_sent() -> None:
    client, sent = fake_client({
        "skills/remote/list": {"data": [{"id": "s1", "name": "Skill", "description": "d"}]},
        "skills/remote/export": {"id": "s1", "path": "/tmp/s1"},
    })
    with pytest.warns(DeprecationWarning, match="skills/remote/list"):
        skills = await client.skills.remote_list()
    with pytest.warns(DeprecationWarning, match="skills/remote/export"):
        exported = await client.skills.remote_export("s1")
    assert [s.id for s in skills] == ["s1"]
    assert exported.path == "/tmp/s1"
    assert [method for method, _ in sent] == ["skills/remote/list", "skills/remote/export"]


async def test_attach_environment_params() -> None:
    client, sent = fake_client({})
    await fake_session(client).attach_environment("env-1", "/work", turn_id="turn-1")
    params = {"cwd": "/work", "environmentId": "env-1", "threadId": "thread-1", "turnId": "turn-1"}
    assert sent == [("thread/environment/attach", params)]


async def test_sample_params_and_response() -> None:
    response = {
        "responseId": "resp-1",
        "sourceTurnId": "turn-1",
        "text": "Hello",
        "inputTokens": 10,
        "outputTokens": 2,
    }
    client, sent = fake_client({"thread/sample": response})
    session = fake_session(client)
    result = await session.sample("Say hi", expected_turn_id="turn-1", model="gpt-5", stream=True)
    assert (result.text, result.response_id, result.source_turn_id) == ("Hello", "resp-1", "turn-1")
    assert result.output_tokens == 2  # noqa: PLR2004
    params = {
        "threadId": "thread-1",
        "prompt": "Say hi",
        "expectedTurnId": "turn-1",
        "model": "gpt-5",
        "stream": True,
    }
    assert sent == [("thread/sample", params)]


async def test_interrupting_the_turn_of_any_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client = CodexClient()
    sent: list[tuple[str, Any]] = []

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        sent.append((method, params.model_dump(by_alias=True)))
        return {}

    monkeypatch.setattr(client.dispatch, "send_request", send_request)
    await client.turn_interrupt("child", "u")
    assert sent == [("turn/interrupt", {"threadId": "child", "turnId": "u"})]


def test_realtime_item_with_both_spellings() -> None:
    """The item's own fields are snake_case on the wire, those around it camelCase."""
    item = {
        "type": "bemItemPromoted",
        "id": "1",
        "realtimeSessionId": "session",
        "item_id": "item",
        "turn_id": "turn",
        "presentation": {"type": "wholeItem"},
    }
    data = {
        "method": "thread/realtime/item/completed",
        "params": {"threadId": "thread", "item": item},
    }
    event = codex_event_adapter.validate_python(data)
    assert codex_event_adapter.dump_python(event, by_alias=True, exclude_unset=True) == data


async def test_config_write_sends_null_to_remove_a_key() -> None:
    written = {"filePath": "/c.toml", "status": "ok", "version": "1"}
    client, sent = fake_client({"config/value/write": written, "config/batchWrite": written})
    await client.config_value_write("model", None, "replace")
    await client.config_value_write("model", "m", "replace")
    edits = [
        ConfigEdit(key_path="model", value=None, merge_strategy="replace"),
        ConfigEdit(key_path="features.goals", value=False, merge_strategy="upsert"),
    ]
    await client.config_batch_write(edits)
    write = {"keyPath": "model", "mergeStrategy": "replace"}
    assert sent == [
        ("config/value/write", {**write, "value": None}),
        ("config/value/write", {**write, "value": "m"}),
        (
            "config/batchWrite",
            {
                "edits": [
                    {**write, "value": None},
                    {"keyPath": "features.goals", "mergeStrategy": "upsert", "value": False},
                ]
            },
        ),
    ]


async def test_fs_read_directory_recursive_returns_relative_paths_and_skips_symlinks() -> None:
    tree: dict[str, list[dict[str, Any]]] = {
        "/root": [
            {"fileName": "a", "isDirectory": True, "isFile": False},
            {"fileName": "b", "isDirectory": True, "isFile": False},
            {"fileName": "loop", "isDirectory": True, "isFile": False},
        ],
        "/root/a": [
            {"fileName": "__init__.py", "isDirectory": False, "isFile": True},
            {"fileName": "sub", "isDirectory": True, "isFile": False},
        ],
        "/root/a/sub": [{"fileName": "mod.py", "isDirectory": False, "isFile": True}],
        "/root/b": [{"fileName": "__init__.py", "isDirectory": False, "isFile": True}],
    }
    symlinks = {"/root/loop"}
    read_paths: list[str] = []
    client = CodexClient()

    async def send_request(method: str, params: Any = None) -> dict[str, Any]:
        payload = params.model_dump(by_alias=True, exclude_none=True) if params else {}
        path = payload["path"]
        if method == "fs/readDirectory":
            read_paths.append(path)
            return {"entries": tree[path]}
        if method == "fs/getMetadata":
            return {
                "createdAtMs": 0,
                "modifiedAtMs": 0,
                "isDirectory": True,
                "isFile": False,
                "isSymlink": path in symlinks,
            }
        raise AssertionError(f"Unexpected method {method}")

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    entries = await client.fs.read_directory("/root", recursive=True)
    assert [e.file_name for e in entries] == [
        "a",
        "b",
        "loop",
        "a/__init__.py",
        "a/sub",
        "a/sub/mod.py",
        "b/__init__.py",
    ]
    assert "/root/loop" not in read_paths


async def test_skills_list_merges_multiple_cwds_deduplicates_and_logs_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    shared = {
        "name": "shared",
        "description": "Shared skill",
        "path": "/home/.codex/skills/shared/SKILL.md",
        "scope": "user",
        "enabled": True,
    }
    one = {
        "name": "one",
        "description": "Repo A skill",
        "path": "/repo-a/.codex/skills/one/SKILL.md",
        "scope": "repo",
        "enabled": True,
    }
    two = {
        "name": "two",
        "description": "Repo B skill",
        "path": "/repo-b/.codex/skills/two/SKILL.md",
        "scope": "repo",
        "enabled": True,
    }
    response = {
        "data": [
            {
                "cwd": "/repo-a",
                "skills": [shared, one],
                "errors": [
                    {"path": "/repo-a/.codex/skills/bad/SKILL.md", "message": "missing frontmatter"}
                ],
            },
            {"cwd": "/repo-b", "skills": [shared, two], "errors": []},
        ]
    }
    client, _ = fake_client({"skills/list": response})
    with caplog.at_level(logging.WARNING, logger="codexed"):
        skills = await client.skills.list_skills(cwds=["/repo-a", "/repo-b"])
    assert [s.name for s in skills] == ["shared", "one", "two"]
    assert any("missing frontmatter" in r.getMessage() for r in caplog.records)


async def test_account_login_start_accepts_api_key_and_device_code() -> None:
    client, sent = fake_client({
        "account/login/start": {"type": "apiKey"},
    })
    res = await client.account.login_start("apiKey", api_key="sk-test")
    assert res.type == "apiKey"
    assert sent == [("account/login/start", {"type": "apiKey", "apiKey": "sk-test"})]

    client2, sent2 = fake_client({
        "account/login/start": {
            "type": "chatgptDeviceCode",
            "loginId": "l1",
            "userCode": "ABCD",
            "verificationUrl": "https://example.com/device",
        }
    })
    res2 = await client2.account.login_start("chatgptDeviceCode")
    assert res2.type == "chatgptDeviceCode"
    assert sent2 == [("account/login/start", {"type": "chatgptDeviceCode"})]
