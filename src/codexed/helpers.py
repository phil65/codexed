from typing import TYPE_CHECKING, Any

from codexed.models.tool_config import tools_to_config_dict


if TYPE_CHECKING:
    from collections.abc import Mapping

    from codexed.models import McpServerConfig, ToolConfig


def kebab_to_camel(s: str) -> str:
    """Convert kebab-case to camelCase."""
    parts = s.split("-")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def _merge(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge nested tables into a new dict; entries of ``overrides`` win."""
    merged = {**defaults, **overrides}
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(default := defaults.get(key), dict):
            merged[key] = _merge(default, value)
    return merged


def _set_path(table: dict[str, Any], path: list[str], value: Any) -> None:
    """Set the value at ``path``; the tables on the way are copied, not written to."""
    *parents, key = path
    for parent in parents:
        child = table.get(parent)
        table[parent] = dict(child) if isinstance(child, dict) else {}
        table = table[parent]
    table[key] = value


def merge_config(
    config: dict[str, Any] | None,
    tools: list[ToolConfig] | None,
    code_mode: bool | None,
    mcp_servers: Mapping[str, McpServerConfig] | None = None,
    mcp_elicitation_for_approvals: bool | None = None,
    client_mcp_servers: Mapping[str, McpServerConfig] | None = None,
) -> dict[str, Any] | None:
    """Merge tools, code_mode, and mcp_servers into a config dict.

    Returns a new dict; ``config`` (and its nested tables) is left as it is. Entries of
    ``config`` win over the defaults, tools and MCP servers; ``code_mode`` and
    ``mcp_elicitation_for_approvals=True`` are explicit and win over ``config``, while
    ``mcp_elicitation_for_approvals=False`` acts as a default that ``config`` can override.

    ``config`` may have dotted keys (``{"features.shell_tool": False}``). They are written into
    their table if that is sent as well: Codex applies the entries in random order, and a table
    replaces what a dotted key has set in it.

    ``client_mcp_servers`` are those on the command line of the app-server, which the thread has
    anyway. An ``mcp_servers`` table of the thread replaces them, so it gets them as well.
    """
    entries = config or {}
    dotted = {key: value for key, value in entries.items() if "." in key}
    merged = {key: value for key, value in entries.items() if key not in dotted}
    # Copies of the tables filled in below: never write into the caller's dicts.
    features = merged["features"] = dict(merged.get("features") or {})
    features.setdefault("realtime_conversation", True)
    if mcp_elicitation_for_approvals is False:
        features.setdefault("tool_call_mcp_elicitation", False)
    if tools is not None:
        merged = _merge(tools_to_config_dict(tools), merged)
    if mcp_servers or merged.get("mcp_servers"):
        servers = merged["mcp_servers"] = dict(merged.get("mcp_servers") or {})
        for name, srv in {**(client_mcp_servers or {}), **(mcp_servers or {})}.items():
            servers.setdefault(name, srv.model_dump(exclude_none=True))
    for key, value in dotted.items():
        path = key.split(".")
        _set_path(merged, path if path[0] in merged else [key], value)
    if code_mode is not None:
        merged["features"]["code_mode"] = code_mode
    if mcp_elicitation_for_approvals is True:
        merged["features"]["tool_call_mcp_elicitation"] = True
    return merged or None
