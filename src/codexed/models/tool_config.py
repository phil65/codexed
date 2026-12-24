"""Builtin tool configuration models for Codex app-server.

Each builtin tool has a dedicated Pydantic model with a ``type`` discriminator
field.  All tool configs are collected in the ``ToolConfig`` discriminated union
so that ``list[ToolConfig]`` can be used as a typed parameter.

A ``BuiltinToolsConfig`` convenience model groups all tools with named fields,
while :func:`tools_to_config_dict` converts an arbitrary ``list[ToolConfig]``
into the ``config`` dict accepted by ``ThreadStartParams``.

A list is an allowlist, checked against codex-cli 0.180.0:

- **Turned off unless listed**: shell, web search, image generation, view image, plan,
  multi-agent tools, user input requests, permission requests, tool (plugin) suggestions,
  and the tools without a config of their own: thread goals, ``sleep``, the dedicated memory
  tools, the agent message board and Codex's own settings tools.
- **Cannot be turned off**: apply_patch (the model decides whether it is offered) and the MCP
  resource tools (offered with any MCP server or code mode). A list without them raises a
  ``ValueError``.
- **Never offered**: js_repl, agent jobs, artifacts, grep_files, read_file and list_dir.
  Their configs only matter for older Codex versions.
- **Not restricted**: tools of MCP servers, apps (connectors) and plugins, also those from the
  user's Codex config, and dynamic tools. Helpers that only reach the tools above
  or the conversation can remain as well: ``tool_search``, the code mode ``exec`` / ``wait``,
  the clock and messages to the user.
"""

from typing import Annotated, Any, Literal, assert_never

from pydantic import BaseModel, ConfigDict, Discriminator

from codexed.models.v2_protocol import WebSearchContextSize, WebSearchLocation, WebSearchMode


class _ToolConfigBase(BaseModel):
    """Base for individual tool configuration models."""

    model_config = ConfigDict(populate_by_name=True)


# ---------------------------------------------------------------------------
# Shell tool
# ---------------------------------------------------------------------------


class ShellToolConfig(_ToolConfigBase):
    """Configuration for the shell / exec tool."""

    type: Literal["shell"] = "shell"

    allow_login_shell: bool | None = None
    """Whether the model may request a login shell."""


# ---------------------------------------------------------------------------
# Apply-patch tool
# ---------------------------------------------------------------------------


class ApplyPatchToolConfig(_ToolConfigBase):
    """Configuration for the apply_patch tool.

    Codex has no switch for this tool: a list of tools must include it. The sandbox and the
    approval policy decide what it may change (nothing with ``sandbox="read-only"`` and
    ``approval_policy="never"``).
    """

    type: Literal["apply_patch"] = "apply_patch"

    variant: Literal["freeform", "function"] | None = None
    """Patch format variant."""


# ---------------------------------------------------------------------------
# Web search tool
# ---------------------------------------------------------------------------


class WebSearchToolConfig(_ToolConfigBase):
    """Configuration for the web_search tool."""

    type: Literal["web_search"] = "web_search"

    mode: WebSearchMode | None = None
    """Search mode (None: the mode of the Codex config)."""

    context_size: WebSearchContextSize | None = None
    """Amount of context returned from search results."""

    allowed_domains: list[str] | None = None
    """Restrict search to these domains only."""

    location: WebSearchLocation | None = None
    """Approximate user location for localised results."""


# ---------------------------------------------------------------------------
# Image generation tool
# ---------------------------------------------------------------------------


class ImageGenerationToolConfig(_ToolConfigBase):
    """Configuration for the image_generation tool."""

    type: Literal["image_generation"] = "image_generation"


# ---------------------------------------------------------------------------
# View image tool
# ---------------------------------------------------------------------------


class ViewImageToolConfig(_ToolConfigBase):
    """Configuration for the view_image tool."""

    type: Literal["view_image"] = "view_image"


# ---------------------------------------------------------------------------
# Plan tool
# ---------------------------------------------------------------------------


class PlanToolConfig(_ToolConfigBase):
    """Configuration for the update_plan tool."""

    type: Literal["plan"] = "plan"


# ---------------------------------------------------------------------------
# JavaScript REPL tool
# ---------------------------------------------------------------------------


class JsReplToolConfig(_ToolConfigBase):
    """Configuration for the js_repl / js_repl_reset tools."""

    type: Literal["js_repl"] = "js_repl"


# ---------------------------------------------------------------------------
# Collaboration / multi-agent tools
# ---------------------------------------------------------------------------


class CollabToolsConfig(_ToolConfigBase):
    """Configuration for multi-agent collaboration tools.

    Controls ``spawn_agent``, ``send_input``, ``resume_agent``,
    ``wait_agent``, and ``close_agent``.
    """

    type: Literal["collab"] = "collab"


# ---------------------------------------------------------------------------
# Agent jobs tools
# ---------------------------------------------------------------------------


class AgentJobsToolsConfig(_ToolConfigBase):
    """Configuration for CSV-backed agent job tools.

    Controls ``spawn_agents_on_csv`` and ``report_agent_job_result``.
    """

    type: Literal["agent_jobs"] = "agent_jobs"


# ---------------------------------------------------------------------------
# Request user input tool
# ---------------------------------------------------------------------------


class RequestUserInputToolConfig(_ToolConfigBase):
    """Configuration for the request_user_input tool."""

    type: Literal["request_user_input"] = "request_user_input"


# ---------------------------------------------------------------------------
# Request permissions tool
# ---------------------------------------------------------------------------


class RequestPermissionsToolConfig(_ToolConfigBase):
    """Configuration for the request_permissions tool."""

    type: Literal["request_permissions"] = "request_permissions"


# ---------------------------------------------------------------------------
# Artifacts tool
# ---------------------------------------------------------------------------


class ArtifactsToolConfig(_ToolConfigBase):
    """Configuration for the artifacts tool."""

    type: Literal["artifacts"] = "artifacts"


# ---------------------------------------------------------------------------
# Grep files tool (experimental)
# ---------------------------------------------------------------------------


class GrepFilesToolConfig(_ToolConfigBase):
    """Configuration for the grep_files tool (experimental)."""

    type: Literal["grep_files"] = "grep_files"


# ---------------------------------------------------------------------------
# Read file tool (experimental)
# ---------------------------------------------------------------------------


class ReadFileToolConfig(_ToolConfigBase):
    """Configuration for the read_file tool (experimental)."""

    type: Literal["read_file"] = "read_file"


# ---------------------------------------------------------------------------
# List dir tool (experimental)
# ---------------------------------------------------------------------------


class ListDirToolConfig(_ToolConfigBase):
    """Configuration for the list_dir tool (experimental)."""

    type: Literal["list_dir"] = "list_dir"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Tool search / suggest
# ---------------------------------------------------------------------------


class ToolSearchToolConfig(_ToolConfigBase):
    """Configuration for the tool_search tool (requires apps)."""

    type: Literal["tool_search"] = "tool_search"


class ToolSuggestToolConfig(_ToolConfigBase):
    """Configuration for the tool_suggest tool (requires discoverable tools)."""

    type: Literal["tool_suggest"] = "tool_suggest"


# ---------------------------------------------------------------------------
# MCP resource tools
# ---------------------------------------------------------------------------


class McpResourceToolsConfig(_ToolConfigBase):
    """Configuration for MCP resource browsing tools.

    Controls ``list_mcp_resources``, ``list_mcp_resource_templates``,
    and ``read_mcp_resource``.

    Codex has no switch for these tools (it offers them with any MCP server): a list of
    tools must include them.
    """

    type: Literal["mcp_resources"] = "mcp_resources"


# ===========================================================================
# Discriminated union
# ===========================================================================

ToolConfig = Annotated[
    ShellToolConfig
    | ApplyPatchToolConfig
    | WebSearchToolConfig
    | ImageGenerationToolConfig
    | ViewImageToolConfig
    | PlanToolConfig
    | JsReplToolConfig
    | CollabToolsConfig
    | AgentJobsToolsConfig
    | RequestUserInputToolConfig
    | RequestPermissionsToolConfig
    | ArtifactsToolConfig
    | GrepFilesToolConfig
    | ReadFileToolConfig
    | ListDirToolConfig
    | ToolSearchToolConfig
    | ToolSuggestToolConfig
    | McpResourceToolsConfig,
    Discriminator("type"),
]
"""Discriminated union of all builtin tool configurations."""


# ===========================================================================
# Conversion helpers
# ===========================================================================


_ALWAYS_ON = (ApplyPatchToolConfig, McpResourceToolsConfig)
"""Tools Codex has no switch for."""


def _tools_off() -> dict[str, Any]:
    """Return a config dict that turns off every builtin tool Codex has a switch for."""
    return {
        "features": {
            "shell_tool": False,
            "view_image": False,
            "image_generation": False,
            "js_repl": False,
            "multi_agent": False,
            "multi_agent_v2": False,
            "agent_message_board": False,
            "enable_fanout": False,
            "request_permissions_tool": False,
            "code_mode": False,
            "artifact": False,
            "tool_suggest": False,
            "goals": False,
            "sleep_tool": False,
            "config_tools": False,
        },
        "web_search": "disabled",
        # Wins over the multi-agent version of the model, unlike the feature flags.
        "agents": {"enabled": False},
        "memories": {"dedicated_tools": False},
        "tools": {
            "view_image": False,  # Older Codex versions, now a feature
            "update_plan": {"enabled": False},
            "experimental_request_user_input": {"enabled": False},
        },
    }


def tools_to_config_dict(tools: list[ToolConfig]) -> dict[str, Any]:
    """Convert a list of tool configs into the ``config`` dict for ``ThreadStartParams``.

    The list is an allowlist: builtin tools that are not in it are turned off. See the
    module docstring for what that covers.

    Example::

        config = tools_to_config_dict([    # enable only these
            WebSearchToolConfig(mode="live", context_size="high"),
            ApplyPatchToolConfig(),        # Codex cannot turn these two off
            McpResourceToolsConfig(),
        ])

    Raises:
        ValueError: The list lacks a tool that Codex cannot turn off.
    """
    if missing := [t.__name__ for t in _ALWAYS_ON if not any(isinstance(i, t) for i in tools)]:
        raise ValueError(
            "Codex has no switch to turn off the tools of "
            f"{' and '.join(missing)}: add {', '.join(f'{name}()' for name in missing)} to the "
            "tools if the model may have them, and limit apply_patch with the sandbox. "
            "For a thread without any builtin tool, use isolated_dynamic_tools=True instead."
        )

    config = _tools_off()
    features: dict[str, Any] = config["features"]
    tools_section: dict[str, Any] = config["tools"]
    experimental_tools: list[str] = []

    for tool in tools:
        match tool:
            case ShellToolConfig(allow_login_shell=allow_login):
                features["shell_tool"] = True
                if allow_login is not None:
                    config["allow_login_shell"] = allow_login

            case ApplyPatchToolConfig(variant=variant):
                config["include_apply_patch_tool"] = True
                match variant:
                    case "freeform":
                        features["apply_patch_freeform"] = True
                    case "function":
                        features["apply_patch_freeform"] = False
                    case None:
                        pass
                    case _ as unreachable:
                        assert_never(unreachable)

            case WebSearchToolConfig(
                mode=mode,
                context_size=context_size,
                allowed_domains=allowed_domains,
                location=location,
            ):
                if mode is not None:
                    config["web_search"] = mode
                else:
                    del config["web_search"]
                ws_config: dict[str, Any] = {}
                if context_size is not None:
                    ws_config["context_size"] = context_size
                if allowed_domains is not None:
                    ws_config["allowed_domains"] = allowed_domains
                if location is not None and (loc := location.model_dump(exclude_none=True)):
                    ws_config["location"] = loc
                if ws_config:
                    tools_section["web_search"] = ws_config

            case ImageGenerationToolConfig():
                features["image_generation"] = True

            case ViewImageToolConfig():
                features["view_image"] = True
                tools_section["view_image"] = True

            case PlanToolConfig():
                tools_section["update_plan"] = {"enabled": True}

            case RequestUserInputToolConfig():
                tools_section["experimental_request_user_input"] = {"enabled": True}

            case JsReplToolConfig():
                features["js_repl"] = True

            case CollabToolsConfig():
                features["multi_agent"] = True
                features.pop("multi_agent_v2", None)  # The model or the user's config decides
                config["agents"] = {"enabled": True}

            case AgentJobsToolsConfig():
                features["enable_fanout"] = True

            case RequestPermissionsToolConfig():
                features["request_permissions_tool"] = True

            case ArtifactsToolConfig():
                features["artifact"] = True

            case ToolSuggestToolConfig():
                features["tool_suggest"] = True

            case GrepFilesToolConfig():
                experimental_tools.append("grep_files")

            case ReadFileToolConfig():
                experimental_tools.append("read_file")

            case ListDirToolConfig():
                experimental_tools.append("list_dir")

            case ToolSearchToolConfig() | McpResourceToolsConfig():
                pass  # No config keys: Codex offers these when there is something to find

    if experimental_tools:
        config["experimental_supported_tools"] = experimental_tools

    return config


# ===========================================================================
# Combined configuration (convenience)
# ===========================================================================


class BuiltinToolsConfig(BaseModel):
    """Combined configuration for all Codex builtin tools.

    Provides named fields as a convenience over ``list[ToolConfig]``.
    Call :meth:`to_config_dict` to obtain the ``config`` dict for
    ``ThreadStartParams``, or :meth:`to_tool_list` to get a
    ``list[ToolConfig]``.

    Example::

        tools = BuiltinToolsConfig(
            web_search=WebSearchToolConfig(mode="live", context_size="high"),
            apply_patch=ApplyPatchToolConfig(),
            mcp_resources=McpResourceToolsConfig(),
        )
        params = ThreadStartParams(config=tools.to_config_dict())
    """

    model_config = ConfigDict(populate_by_name=True)

    shell: ShellToolConfig | None = None
    apply_patch: ApplyPatchToolConfig | None = None
    web_search: WebSearchToolConfig | None = None
    image_generation: ImageGenerationToolConfig | None = None
    view_image: ViewImageToolConfig | None = None
    plan: PlanToolConfig | None = None
    js_repl: JsReplToolConfig | None = None
    collab: CollabToolsConfig | None = None
    agent_jobs: AgentJobsToolsConfig | None = None
    request_user_input: RequestUserInputToolConfig | None = None
    request_permissions: RequestPermissionsToolConfig | None = None
    artifacts: ArtifactsToolConfig | None = None
    grep_files: GrepFilesToolConfig | None = None
    read_file: ReadFileToolConfig | None = None
    list_dir: ListDirToolConfig | None = None
    tool_search: ToolSearchToolConfig | None = None
    tool_suggest: ToolSuggestToolConfig | None = None
    mcp_resources: McpResourceToolsConfig | None = None

    def to_tool_list(self) -> list[ToolConfig]:
        """Return only explicitly set tool configs as a list."""
        return [
            v
            for v in (
                self.shell,
                self.apply_patch,
                self.web_search,
                self.image_generation,
                self.view_image,
                self.plan,
                self.js_repl,
                self.collab,
                self.agent_jobs,
                self.request_user_input,
                self.request_permissions,
                self.artifacts,
                self.grep_files,
                self.read_file,
                self.list_dir,
                self.tool_search,
                self.tool_suggest,
                self.mcp_resources,
            )
            if v is not None
        ]

    def to_config_dict(self) -> dict[str, Any]:
        """Serialize into a flat config dict for ``ThreadStartParams.config``.

        Only explicitly set tools are enabled, the others are turned off (see
        :func:`tools_to_config_dict`). An empty ``BuiltinToolsConfig``
        produces an empty dict (server defaults preserved).

        Raises:
            ValueError: A tool that Codex cannot turn off is not set.
        """
        tool_list = self.to_tool_list()
        if not tool_list:
            return {}
        return tools_to_config_dict(tool_list)
