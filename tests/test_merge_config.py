"""merge_config: the per-thread config built from config, tools, code mode and MCP servers."""

import copy

from codexed.helpers import merge_config
from codexed.models import (
    ApplyPatchToolConfig,
    HttpMcpServer,
    McpResourceToolsConfig,
    ShellToolConfig,
    ToolConfig,
    WebSearchToolConfig,
)


ALWAYS_ON: list[ToolConfig] = [ApplyPatchToolConfig(), McpResourceToolsConfig()]


def test_the_callers_config_is_not_modified() -> None:
    config = {"features": {"web_search": True}, "mcp_servers": {"mine": {"url": "x"}}}
    before = copy.deepcopy(config)
    merged = merge_config(
        config,
        [*ALWAYS_ON, ShellToolConfig()],
        True,
        {"extra": HttpMcpServer(url="u")},
        mcp_elicitation_for_approvals=True,
    )
    assert config == before
    assert merged is not None
    assert merged["features"]["code_mode"] is True
    assert merged["features"]["tool_call_mcp_elicitation"] is True
    assert set(merged["mcp_servers"]) == {"mine", "extra"}


def test_explicit_feature_values_in_the_config_win_over_the_defaults() -> None:
    config = {"features": {"hooks": False, "realtime_conversation": False}}
    assert merge_config(config, None, None) == config


def test_defaults_without_a_config() -> None:
    """No `hooks`: it would win over a `hooks = false` in the user's config.toml."""
    assert merge_config(None, None, None) == {"features": {"realtime_conversation": True}}


def test_config_entries_win_over_tools_and_mcp_servers() -> None:
    config = {"features": {"shell_tool": False}, "mcp_servers": {"a": {"url": "mine"}}}
    merged = merge_config(
        config, [*ALWAYS_ON, ShellToolConfig()], None, {"a": HttpMcpServer(url="u")}
    )
    assert merged is not None
    assert merged["features"]["shell_tool"] is False
    assert merged["mcp_servers"]["a"] == {"url": "mine"}


def test_tools_restrict_next_to_other_settings_of_the_same_tables() -> None:
    config = {
        "features": {"hooks": False},
        "agents": {"max_depth": 2},
        "tools": {"web_search": {"location": {"city": "Berlin"}}, "update_plan": {}},
    }
    web_search = WebSearchToolConfig(mode="live", context_size="high")
    merged = merge_config(config, [*ALWAYS_ON, web_search], None)
    assert merged is not None
    assert merged["features"]["hooks"] is False
    assert merged["features"]["shell_tool"] is False
    assert merged["agents"] == {"enabled": False, "max_depth": 2}
    assert merged["tools"]["update_plan"] == {"enabled": False}
    assert merged["tools"]["web_search"] == {
        "context_size": "high",
        "location": {"city": "Berlin"},
    }


def test_dotted_keys_are_written_into_the_tables_that_are_sent() -> None:
    config = {
        "features.shell_tool": True,
        "features.code_mode": False,
        "features.tool_call_mcp_elicitation": False,
        "mcp_servers": {"mine": {"url": "x"}},
        "mcp_servers.extra.enabled": False,
        "mcp_servers.mine.url": "y",
        "model": "m",
    }
    before = copy.deepcopy(config)
    merged = merge_config(
        config,
        ALWAYS_ON,
        True,
        {"extra": HttpMcpServer(url="u")},
        mcp_elicitation_for_approvals=True,
    )
    assert config == before
    assert merged is not None
    assert not [key for key in merged if "." in key]
    assert merged["features"]["shell_tool"] is True  # wins over the list of tools
    assert merged["features"]["code_mode"] is True  # explicit parameters win over the config
    assert merged["features"]["tool_call_mcp_elicitation"] is True
    assert merged["mcp_servers"] == {
        "mine": {"url": "y"},
        "extra": {"url": "u", "enabled": False},
    }
    assert merged["model"] == "m"


def test_dotted_keys_of_tables_that_are_not_sent_stay_as_they_are() -> None:
    """As a table, `mcp_servers` would replace the servers given on the command line."""
    config = {"mcp_servers.docs.enabled": False}
    assert merge_config(config, None, None) == {
        "features": {"realtime_conversation": True},
        "mcp_servers.docs.enabled": False,
    }


def test_servers_of_the_client_stay_next_to_those_of_the_thread() -> None:
    """The table of a thread replaces the one on the command line of the app-server."""
    client_servers = {"docs": HttpMcpServer(url="client"), "fs": HttpMcpServer(url="client")}
    by_parameter = merge_config(
        None,
        None,
        None,
        {"fs": HttpMcpServer(url="thread"), "own": HttpMcpServer(url="thread")},
        client_mcp_servers=client_servers,
    )
    table = {"fs": {"url": "thread"}, "own": {"url": "thread"}}
    by_config = merge_config({"mcp_servers": table}, None, None, client_mcp_servers=client_servers)
    for merged in (by_parameter, by_config):
        assert merged is not None
        urls = {name: server["url"] for name, server in merged["mcp_servers"].items()}
        assert urls == {"docs": "client", "fs": "thread", "own": "thread"}
    # Without servers of its own, the thread has those of the command line already
    for config in (None, {"mcp_servers.docs.enabled": False}):
        merged = merge_config(config, None, None, client_mcp_servers=client_servers)
        assert merged is not None
        assert "mcp_servers" not in merged


def test_mcp_elicitation_for_approvals_false_sets_default_without_overriding_config() -> None:
    merged = merge_config(None, None, None, mcp_elicitation_for_approvals=False)
    assert merged is not None
    assert merged["features"]["tool_call_mcp_elicitation"] is False

    kept = merge_config(
        {"features": {"tool_call_mcp_elicitation": True}},
        None,
        None,
        mcp_elicitation_for_approvals=False,
    )
    assert kept is not None
    assert kept["features"]["tool_call_mcp_elicitation"] is True


async def test_client_sets_tool_call_mcp_elicitation_based_on_registered_handler() -> None:
    from typing import Any

    from codexed import CodexClient
    from codexed.models import McpServerElicitationResponse, ToolRequestUserInputResponse

    async def user_input(_params: Any) -> ToolRequestUserInputResponse:
        return ToolRequestUserInputResponse(answers={})

    async def elicitation(_params: Any) -> McpServerElicitationResponse:
        return McpServerElicitationResponse(action="accept")

    async def capture_features(client: CodexClient, config: dict[str, Any] | None = None) -> Any:
        sent: list[dict[str, Any]] = []

        async def send_request(method: str, params: Any = None) -> dict[str, Any]:
            sent.append(params.model_dump(by_alias=True, exclude_none=True))
            return {
                "thread": {
                    "id": "t1",
                    "cliVersion": "0.180.0",
                    "createdAt": 1,
                    "updatedAt": 1,
                    "cwd": "/",
                    "ephemeral": True,
                    "modelProvider": "openai",
                    "preview": "",
                    "source": "appServer",
                    "status": {"type": "idle"},
                    "turns": [],
                },
                "model": "m",
                "modelProvider": "openai",
                "cwd": "/",
                "approvalPolicy": "on-request",
                "sandbox": {"type": "readOnly"},
            }

        client.dispatch.send_request = send_request  # type: ignore[method-assign]
        await client.thread_start(config=config)
        return sent[0]["config"]["features"]

    # No elicitation handler (e.g. only on_user_input): turns the feature off so on_user_input runs
    assert (await capture_features(CodexClient(on_user_input=user_input)))[
        "tool_call_mcp_elicitation"
    ] is False
    # Explicit config wins over the automatic False default
    assert (
        await capture_features(
            CodexClient(on_user_input=user_input),
            config={"features": {"tool_call_mcp_elicitation": True}},
        )
    )["tool_call_mcp_elicitation"] is True
    # With on_mcp_elicitation registered: leave Codex's default alone
    assert "tool_call_mcp_elicitation" not in await capture_features(
        CodexClient(on_mcp_elicitation=elicitation)
    )
    # With set_auto_approve(): elicitation handler is registered, leave Codex's default alone
    auto_client = CodexClient()
    auto_client.set_auto_approve()
    assert "tool_call_mcp_elicitation" not in await capture_features(auto_client)
    # Explicit mcp_elicitation_for_approvals=True forces it on
    assert (await capture_features(CodexClient(mcp_elicitation_for_approvals=True)))[
        "tool_call_mcp_elicitation"
    ] is True
