"""MCP server configuration models."""

import json
import re
from typing import TYPE_CHECKING, Any, Literal

from mcp.types import BlobResourceContents, TextResourceContents
from pydantic import BaseModel, ConfigDict, Field


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


ResourceContents = TextResourceContents | BlobResourceContents

type ToolApprovalMode = Literal["auto", "prompt", "writes", "approve"]
"""When Codex asks before calling a server's tools (``default_tools_approval_mode``).

- ``auto``: Codex's default; asks unless the tool is annotated read-only, or
  non-destructive and closed-world. Under approval policy ``never`` it rejects them.
- ``prompt``: always asks.
- ``writes``: asks unless the tool is annotated read-only.
- ``approve``: never asks.
"""


class _McpServer(BaseModel):
    """Settings every kind of MCP server has.

    ``env`` and ``http_headers`` usually hold secrets: repr and validation errors leave out
    their values.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = True
    default_tools_approval_mode: ToolApprovalMode | None = None
    """When Codex asks before calling this server's tools (Codex's default: ``auto``)."""
    enabled_tools: list[str] | None = None
    """The only tools to offer from this server (None: all)."""
    disabled_tools: list[str] | None = None
    """Tools not to offer from this server (taken out of ``enabled_tools`` too)."""
    startup_timeout_sec: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    """How long the server may take to start and list its tools."""
    tool_timeout_sec: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    """How long a tool call may take."""

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        for name, value in super().__repr_args__():
            if name in ("env", "http_headers") and value:
                yield name, dict.fromkeys(value, "***")
            else:
                yield name, value

    def to_config_toml(self, name: str) -> str:
        """The ``mcp_servers`` entry as a ``--config`` override.

        A name that is no bare TOML key (``my.server``) needs an override of the whole table,
        which replaces the overrides of other servers: see `mcp_servers_to_config_toml`.
        """
        if _is_bare_key(name):
            return f"mcp_servers.{name}={self._to_inline_table()}"
        return mcp_servers_to_config_toml({name: self})

    def _to_inline_table(self) -> str:
        values = self.model_dump(exclude_none=True, exclude_defaults=True)
        parts = [
            f"{key} = {_toml_value(values[key])}" for key in self._toml_keys() if key in values
        ]
        return f"{{{', '.join(parts)}}}"

    @classmethod
    def _toml_keys(cls) -> list[str]:
        """Field order in the config: the subclass's own first."""
        shared = list(_McpServer.model_fields)
        return [key for key in cls.model_fields if key not in shared] + shared


class StdioMcpServer(_McpServer):
    """MCP server running as a subprocess via stdio transport."""

    command: str
    args: list[str] = []
    env: dict[str, str] | None = None


class HttpMcpServer(_McpServer):
    """MCP server accessible via HTTP/SSE transport."""

    url: str
    bearer_token_env_var: str | None = None
    http_headers: dict[str, str] | None = None


def _toml_value(value: Any) -> str:
    """``value`` as TOML (a JSON string is a valid TOML basic string, DEL aside)."""
    match value:
        case bool() | int() | float() | str():
            return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
        case list():
            return f"[{', '.join(_toml_value(item) for item in value)}]"
        case dict():
            items = (f"{_toml_key(key)} = {_toml_value(item)}" for key, item in value.items())
            return f"{{{', '.join(items)}}}"
        case _:
            raise TypeError(f"Not a config value: {type(value).__name__}")


def _is_bare_key(key: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]+", key) is not None


def _toml_key(key: str) -> str:
    return key if _is_bare_key(key) else _toml_value(key)


McpServerConfig = StdioMcpServer | HttpMcpServer


def mcp_servers_to_config_toml(servers: Mapping[str, _McpServer]) -> str:
    """All ``servers`` as one ``--config`` override.

    Codex splits the key of an override at every dot, quoted or not: only inside of the value
    can a server name have one.
    """
    tables = (f"{_toml_key(name)} = {srv._to_inline_table()}" for name, srv in servers.items())
    return f"mcp_servers={{{', '.join(tables)}}}"
