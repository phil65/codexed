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
    merged = merge_config({"features": {"hooks": False}}, None, None)
    assert merged is not None
    assert merged["features"]["hooks"] is False
    assert merged["features"]["realtime_conversation"] is True


def test_defaults_without_a_config() -> None:
    assert merge_config(None, None, None) == {
        "features": {"hooks": True, "realtime_conversation": True}
    }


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
