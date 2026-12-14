"""MCP server configs reach Codex with their tool approval mode."""

import tomllib

from pydantic import ValidationError
import pytest

from codexed.helpers import merge_config
from codexed.models import HttpMcpServer, StdioMcpServer


def test_approval_mode_in_the_command_line_config() -> None:
    http = HttpMcpServer(url="http://127.0.0.1:1/mcp", default_tools_approval_mode="approve")
    stdio = StdioMcpServer(command="srv", default_tools_approval_mode="writes")
    assert http.to_config_toml("a") == (
        'mcp_servers.a={url = "http://127.0.0.1:1/mcp", default_tools_approval_mode = "approve"}'
    )
    assert 'default_tools_approval_mode = "writes"' in stdio.to_config_toml("b")
    assert "default_tools_approval_mode" not in HttpMcpServer(url="u").to_config_toml("c")


def test_approval_mode_in_a_threads_config() -> None:
    server = HttpMcpServer(url="u", default_tools_approval_mode="approve")
    config = merge_config(None, None, None, {"a": server})
    assert config is not None
    assert config["mcp_servers"]["a"] == {
        "url": "u",
        "enabled": True,
        "default_tools_approval_mode": "approve",
    }


def test_tool_filters_and_timeouts() -> None:
    server = StdioMcpServer(
        command="srv",
        enabled_tools=["read", 'od"d'],
        disabled_tools=["write"],
        startup_timeout_sec=5,
        tool_timeout_sec=30.5,
    )
    toml = server.to_config_toml("a")
    assert tomllib.loads(toml.replace("mcp_servers.a=", "a="))["a"] == {
        "command": "srv",
        "enabled_tools": ["read", 'od"d'],
        "disabled_tools": ["write"],
        "startup_timeout_sec": 5.0,
        "tool_timeout_sec": 30.5,
    }
    config = merge_config(None, None, None, {"a": server})
    assert config is not None
    assert config["mcp_servers"]["a"]["disabled_tools"] == ["write"]


def test_values_are_escaped_for_toml() -> None:
    env = {"KEY": 'say "hi"', "my.key": "ü\n"}
    server = StdioMcpServer(command=r"C:\tools\srv.exe", args=['a "b"'], env=env)
    parsed = tomllib.loads(server.to_config_toml("a").replace("mcp_servers.a=", "a="))["a"]
    assert parsed == {"command": r"C:\tools\srv.exe", "args": ['a "b"'], "env": env}


@pytest.mark.parametrize("timeout", [float("inf"), float("nan"), 0, -1])
def test_timeouts_codex_would_not_take(timeout: float) -> None:
    with pytest.raises(ValidationError):
        StdioMcpServer(command="srv", tool_timeout_sec=timeout)
