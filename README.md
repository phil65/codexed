# Codexed

[![PyPI License](https://img.shields.io/pypi/l/codexed.svg)](https://pypi.org/project/codexed/)
[![Package status](https://img.shields.io/pypi/status/codexed.svg)](https://pypi.org/project/codexed/)
[![Monthly downloads](https://img.shields.io/pypi/dm/codexed.svg)](https://pypi.org/project/codexed/)
[![Distribution format](https://img.shields.io/pypi/format/codexed.svg)](https://pypi.org/project/codexed/)
[![Wheel availability](https://img.shields.io/pypi/wheel/codexed.svg)](https://pypi.org/project/codexed/)
[![Python version](https://img.shields.io/pypi/pyversions/codexed.svg)](https://pypi.org/project/codexed/)
[![Implementation](https://img.shields.io/pypi/implementation/codexed.svg)](https://pypi.org/project/codexed/)
[![Releases](https://img.shields.io/github/downloads/phil65/codexed/total.svg)](https://github.com/phil65/codexed/releases)
[![Github Contributors](https://img.shields.io/github/contributors/phil65/codexed)](https://github.com/phil65/codexed/graphs/contributors)
[![Github Forks](https://img.shields.io/github/forks/phil65/codexed)](https://github.com/phil65/codexed/forks)
[![Github Issues](https://img.shields.io/github/issues/phil65/codexed)](https://github.com/phil65/codexed/issues)
[![Github Issues](https://img.shields.io/github/issues-pr/phil65/codexed)](https://github.com/phil65/codexed/pulls)
[![Github Watchers](https://img.shields.io/github/watchers/phil65/codexed)](https://github.com/phil65/codexed/watchers)
[![Github Stars](https://img.shields.io/github/stars/phil65/codexed)](https://github.com/phil65/codexed/stars)
[![Github Repository size](https://img.shields.io/github/repo-size/phil65/codexed)](https://github.com/phil65/codexed)
[![Github last commit](https://img.shields.io/github/last-commit/phil65/codexed)](https://github.com/phil65/codexed/commits)
[![Github release date](https://img.shields.io/github/release-date/phil65/codexed)](https://github.com/phil65/codexed/releases)
[![Github language count](https://img.shields.io/github/languages/count/phil65/codexed)](https://github.com/phil65/codexed)
[![Github commits this month](https://img.shields.io/github/commit-activity/m/phil65/codexed)](https://github.com/phil65/codexed)
[![Package status](https://codecov.io/gh/phil65/codexed/branch/main/graph/badge.svg)](https://codecov.io/gh/phil65/codexed/)
[![PyUp](https://pyup.io/repos/github/phil65/codexed/shield.svg)](https://pyup.io/repos/github/phil65/codexed/)

[Read the documentation!](https://phil65.github.io/codexed/)

Typed, async Python client for the [Codex](https://github.com/openai/codex) `app-server`
JSON-RPC protocol. `codexed` starts `codex app-server` as a subprocess (or connects to a
remote one via WebSocket), lets you create and resume threads, run turns and stream every
server notification as a pydantic model.

## Installation

```bash
pip install codexed
# WebSocket transport for remote app-servers
pip install "codexed[websocket]"
```

The `codex` CLI must be installed and logged in for the default subprocess transport.

## Quickstart

```python
import asyncio

from codexed import CodexClient, ItemAgentMessageDeltaNotification, TurnCompletedEvent


async def main() -> None:
    async with CodexClient() as client:
        session = await client.thread_start(cwd=".")
        async for event in session.turn_stream("Summarize this repository"):
            match event:
                case ItemAgentMessageDeltaNotification(params=params):
                    print(params.delta, end="", flush=True)
                case TurnCompletedEvent():
                    print()


asyncio.run(main())
```

Events are a discriminated union (`codexed.CodexEvent`) keyed on the JSON-RPC `method`;
each event's payload lives in `.params`. `turn_stream` ends after `TurnCompletedEvent` and
raises `TurnFailedError` when the server reports a final error (an `error` event with
`will_retry=True`, a stream error Codex retries itself, is only yielded).

### Structured output

```python
from pydantic import BaseModel


class FileList(BaseModel):
    files: list[str]
    total: int


async with CodexClient() as client:
    session = await client.thread_start(cwd=".")
    result = await session.turn_stream_structured("List the Python files", FileList)
    print(result.files)
```

### MCP servers, tools and approvals

```python
from codexed import CodexClient, HttpMcpServer, StdioMcpServer
from codexed.models.tool_config import (
    ApplyPatchToolConfig,
    McpResourceToolsConfig,
    ShellToolConfig,
    WebSearchToolConfig,
)

mcp_servers = {
    "docs": HttpMcpServer(url="http://localhost:8000/mcp"),
    "fs": StdioMcpServer(command="npx", args=["-y", "@modelcontextprotocol/server-filesystem"]),
}

async with CodexClient(mcp_servers=mcp_servers) as client:
    client.set_auto_approve()  # or pass on_approval=... / on_user_input=... to CodexClient
    session = await client.thread_start(
        cwd=".",
        # The only builtin tools the model gets. Codex cannot turn off the last two.
        tools=[
            ShellToolConfig(),
            WebSearchToolConfig(),
            ApplyPatchToolConfig(),
            McpResourceToolsConfig(),
        ],
    )
```

`tools` restricts Codex's builtin tools; without it the model gets Codex's defaults.

- Codex has no switch for `apply_patch` and the MCP resource tools. A list without them
  raises a `ValueError` instead of leaving them on unnoticed. The sandbox limits what
  `apply_patch` can change.
- Tools of MCP servers, apps and plugins are not affected, also those of the user's Codex
  config. Turn them off with e.g. `config={"features": {"apps": False, "plugins": False}}`.
- Codex does not store the list with the thread: pass `tools` to `thread_resume` and
  `fork` too.
- For a thread without any builtin tool, use `isolated_dynamic_tools=True`.

### Realtime voice (WebRTC)

A WebRTC peer (a browser `RTCPeerConnection`, or `aiortc`) makes an SDP offer with an
audio track and an `oai-events` data channel. Codex creates the call and returns the SDP
answer; audio then flows between the peer and OpenAI directly.

```python
from codexed import CodexClient, RealtimeError
from codexed.models import WebrtcThreadRealtimeStartTransport

async with CodexClient() as client:
    session = await client.thread_start(cwd=".")
    transport = WebrtcThreadRealtimeStartTransport(sdp=offer)
    try:
        async with session.realtime("audio", transport=transport, version="v3") as rt:
            send_answer_to_peer(rt.sdp_answer)
            async for event in rt:  # transcripts, items, handoffs, closed
                ...
    except RealtimeError as e:  # e.g. an invalid offer or a usage limit
        ...
```

Which credentials pay for realtime is decided by `codex app-server`, not by codexed: with a
ChatGPT login a WebRTC call runs on the ChatGPT plan; the websocket transport (the default
when no `transport` is given) needs an API key login, or `OPENAI_API_KEY` in the
environment. WebRTC calls need realtime `v3`, which a plain API account may not have access
to (`quicksilver_v2_access_denied`); the websocket transport works with `v2` there. codexed passes its environment to the app-server unchanged; to hide a key
from it, blank it: `CodexClient(env_vars={"OPENAI_API_KEY": "", "CODEX_API_KEY": ""})`
(Codex ignores empty values).

### Remote app-server

```python
from codexed import CodexClient, WebSocketTransport

transport = WebSocketTransport("ws://localhost:4500", auth_token="...")
async with CodexClient(transport=transport) as client:
    models = await client.model_list()
```

## Features

- Full thread lifecycle: `thread_start`, `thread_resume`, `thread_fork`, `thread_list`,
  `thread_delete`, stored threads without loading them (`thread_read`, `thread_turns_list`,
  `thread_metadata_list`), plus per-thread `Session` operations (steer, interrupt, review, revert,
  compact, rename, archive, delete, inject items, MCP tool calls and resource reads).
- Side chats (experimental upstream): `thread_fork(attach_to_source=True,
  thread_source="tui_side_chat")`, `thread_list(attached_to_thread_id=...)` and
  `thread_delete(..., saved_side_chat_ids=[...])`.
- Guardian reviews (experimental upstream): `session.guardian_review(tool_call)` asks the
  Guardian reviewer whether a tool call would be allowed, without executing it.
- Thread samples and environments (experimental upstream): `session.sample(prompt,
  expected_turn_id=...)` samples one model response from the thread's context without
  starting a turn; `session.attach_environment(environment_id, cwd, turn_id=...)` attaches a
  prepared environment during an active turn.
- Streaming events as typed pydantic models, token usage tracking (`session.usage`), and
  listeners for events outside a turn (`client.add_event_listener`).
- Structured output via pydantic models (`turn_stream_structured`).
- Programmatic MCP server injection (global or per thread) and builtin tool configuration.
- Server-request handlers for command, file-change and permission approvals, user input, dynamic tool
  calls and MCP elicitation.
- Sub-APIs for account and rate limits (`client.account`), file system (`client.fs`), skills,
  plugins and marketplace, config read/write, models, apps and experimental features.
- Realtime sessions (`session.realtime(...)`): websocket, WebRTC (SDP answer as
  `rt.sdp_answer`) and existing-call transports, all `thread/realtime/start` options,
  text / speech / audio input, timeline listing (`session.realtime_list`) and
  `client.realtime_list_voices()`. The voice is a ChatGPT account preference
  (`client.account.voice_settings_read()` / `voice_settings_write(voice)`), not a start option.
- Protocol models generated from the Codex app-server JSON schema, JSON-RPC errors mapped to
  exceptions (`CodexRequestError`, `ServerBusyError`, ..., `is_retryable_error`).

## License

MIT
