"""MCP server configs reach Codex with their tool approval mode."""

import sys
import tomllib
from typing import TYPE_CHECKING

from pydantic import ValidationError
import pytest

from codexed.helpers import merge_config
from codexed.models import HttpMcpServer, StdioMcpServer
from codexed.models.mcp_server import mcp_servers_to_config_toml
from codexed.transport import StdioTransport


if TYPE_CHECKING:
    from pathlib import Path

    from codexed.models import McpServerConfig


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


def test_server_names_that_are_no_bare_toml_keys() -> None:
    names = ["plain", "my.server", "io.github.foo/bar", "a=b", 'say "hi"']
    servers: dict[str, McpServerConfig] = {
        name: HttpMcpServer(url=f"http://{i}") for i, name in enumerate(names)
    }
    # Codex takes everything before the first "=" as the path and splits it at the dots
    path, _, value = mcp_servers_to_config_toml(servers).partition("=")
    assert path == "mcp_servers"
    assert tomllib.loads(f"value = {value}")["value"] == {
        name: {"url": f"http://{i}"} for i, name in enumerate(names)
    }
    single = servers["my.server"].to_config_toml("my.server")
    assert single == 'mcp_servers={"my.server" = {url = "http://1"}}'


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang script")
async def test_all_servers_of_the_client_are_one_override(tmp_path: Path) -> None:
    script = tmp_path / "codex"
    argv = tmp_path / "argv"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{argv}"\nexec cat\n')
    script.chmod(0o755)
    transport = StdioTransport(
        str(script), mcp_servers={"a": HttpMcpServer(url="u"), "b.c": StdioMcpServer(command="srv")}
    )
    await transport.start()
    try:
        await transport.send({})  # answered by cat once the arguments are written
        assert await transport.receive() == {}
    finally:
        await transport.stop()
    assert argv.read_text().splitlines() == [
        "app-server",
        "--config",
        'mcp_servers={a = {url = "u"}, "b.c" = {command = "srv"}}',
    ]


@pytest.mark.parametrize("timeout", [float("inf"), float("nan"), 0, -1])
def test_timeouts_codex_would_not_take(timeout: float) -> None:
    with pytest.raises(ValidationError):
        StdioMcpServer(command="srv", tool_timeout_sec=timeout)
