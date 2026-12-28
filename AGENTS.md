# AGENTS.md

## Overview

`codexed` is an async Python client for the [Codex](https://github.com/openai/codex)
`app-server` JSON-RPC protocol. It spawns `codex app-server` (or connects to a remote one over
WebSocket), exposes thread/turn operations as typed async methods and streams server
notifications as a pydantic discriminated union of events. It is a dependency of `agentpool`,
so treat the public API (`codexed/__init__.py`, `codexed.models`) as stable.

## Architecture

Layers, bottom to top:

- `src/codexed/transport.py`: `Transport` protocol plus `StdioTransport` (subprocess in its own
  process group, MCP servers passed as `--config` TOML strings; stderr is drained into a tail
  that `close_reason()` reports; `stop()` closes stdin, then TERM/KILLs the group) and
  `WebSocketTransport` (optional `websockets` extra). Newline-delimited JSON in both directions;
  invalid lines are logged and skipped.
- `src/codexed/client/dispatch.py`: `Dispatch`, the domain-free JSON-RPC layer: read loop,
  request id / future correlation, routes notifications (inline, in order) and server-initiated
  requests (one task each) to callbacks. When the read loop ends, pending and later requests
  fail with `TransportClosedError` (exit code, stderr tail) and `on_close` runs.
  Errors are mapped by `exceptions.map_jsonrpc_error`.
- `src/codexed/client/client.py`: `CodexClient` (async context manager; sends `initialize` on enter).
  Global methods (`thread_start/resume/fork/list`, `thread_read` / `thread_turns_list` /
  `thread_metadata_list` (a stored thread without loading it), `model_list`, `config_*`, `command_exec`,
  `mcp_server_*`, `apps_list`, ...). `_handle_notification` validates every notification with
  `codex_event_adapter` (one it rejects, e.g. from a newer codex-cli, is dropped and logged:
  WARNING once per method, then DEBUG) and puts it on the queue keyed `"{thread_id}:{turn_id}"` (or
  `"realtime:{thread_id}"`); events without a running turn go to `add_event_listener` callbacks.
  While a `turn/start` / `review/start` is pending, unrouted turn events are buffered
  (`_begin_turn_start` / `_end_turn_start`): the response and the first events can arrive in
  one read. On close every queue gets `None` and `turn_stream` raises `TransportClosedError`.
  `_handle_server_request` answers approval / user-input / dynamic-tool / elicitation requests via
  handlers registered with `register_handler` (types in `request_handlers.py`). A
  `serverRequest/resolved` notification (answered, or cleared by the server when a turn
  starts, completes or is interrupted) cancels a handler that is still running
  (`Dispatch.cancel_server_request`).
- Sub-APIs hung off the client: `client.account` (`client/account.py`, also caches the latest
  rate-limit snapshot), `client.fs`, `client.plugins`, `client.marketplace`, `client.skills`.
- `src/codexed/client/session.py`: `Session`, a per-thread handle returned by `thread_start` etc.
  `turn_stream()` is an async generator that starts a turn, yields events from its queue until
  `TurnCompletedEvent`, raises `TurnFailedError` on a final `ErrorMessage` (not on
  `will_retry=True`, which Codex retries itself), and records token usage in
  `session.usage`. `turn_stream_structured()` passes a pydantic model as output schema and parses
  `turn.final_response`. Also review, fork, revert, inject items, MCP tool calls, realtime.
- `src/codexed/client/realtime.py`: `RealtimeSession` (audio/text realtime API) and
  `RealtimeStartOptions` (the optional `thread/realtime/start` fields, passed as `**options`
  by `Session.realtime`). `__aenter__` waits for `thread/realtime/started` and, with a WebRTC
  transport, `thread/realtime/sdp` (`sdp_answer`); an error / close before that raises
  `RealtimeError` and sends a stop. Other events seen while starting are yielded first.
  Realtime auth (ChatGPT plan vs. API key) is up to the app-server and its environment:
  codexed must not strip `OPENAI_API_KEY`; callers decide.

Models (`src/codexed/models/`):

- `v2_protocol.py`: ~13k lines **generated** (with [oxmodel](https://github.com/phil65/oxmodel)) from the Codex JSON schema by
  `scripts/generate_codex_reference_models.py`. Excluded from ruff and ty. Do not hand-edit;
  regenerate (needs the `codex` CLI). `v2_types.py` has its literals and scalars, which can be
  imported without the models.
- `events.py`: hand-written event classes and the `CodexEvent` union / `codex_event_adapter`,
  discriminated on `method`. Every event's payload is in **`params`** (not `data`).
- `event_data.py`, `thread_item.py`, `misc.py`, `responses.py`, `request_params.py`: hand-written
  models that override or extend generated ones. `models/__init__.py` re-exports everything.
- `tool_config.py`: builtin tool configs (`ToolConfig` union, `tools_to_config_dict`: an
  allowlist; its docstring lists what Codex enforces, check it against new codex-cli versions),
  `mcp_server.py`: `StdioMcpServer` / `HttpMcpServer` (+ `to_config_toml`).
- `base.py`: `CodexBaseModel` (camelCase aliases, `populate_by_name`; `extra="forbid"` when
  pytest is imported, `"ignore"` otherwise).
  `WireNameModel` (no alias generator) is the base of the generated models: their fields have
  explicit aliases where the JSON name differs, since some objects are snake_case on the wire
  (Responses API items such as `call_id`, `TextUserInput`, config tables).

## Where to look

| Task | Location |
| --- | --- |
| New app-server request method | `client/client.py` (global) or `client/session.py` (thread-scoped) |
| New notification / event type | `models/events.py` (add to `CodexEvent`), re-export in `models/__init__.py` |
| Protocol schema update | `scripts/generate_codex_reference_models.py` -> `models/v2_protocol.py` |
| Approval / server-request handling | `request_handlers.py`, `CodexClient._handle_server_request` |
| Error mapping / retryability | `exceptions.py` |
| Config merging (tools, MCP, features) | `helpers.py` (`merge_config`), `models/tool_config.py` |
| Public exports | `src/codexed/__init__.py` (`__all__`) |
| Usage examples | `examples/`, `src/codexed/README.md` |

## Commands

```bash
uv sync --all-extras                 # setup (default groups: dev, lint, docs)
uv run pytest                        # tests
uv run ruff check . && uv run ruff format --check .   # pinned in the lint group
uv run ty check                      # must pass with no warnings
uv run deptry src                    # dependency hygiene
uv run mknodes build                 # docs (mknodes default site, slow)
uv build
```

`duties.py` wraps these (`duty test`, `duty lint`, `duty lint_check`, `duty build`, `duty update`,
`duty version <bump>`). CI (`.github/workflows/build.yml`) runs ruff and ty once (lint job) and
`pytest -n auto` on 3.14/3.15 x linux/macos/windows; 3.16 (pre-release) and free-threaded
3.14t are allowed to fail. Branch pushes run a core matrix (Linux, Windows on 3.14); tags,
pull requests, the weekly and manual runs the full one.

## Conventions

- Python >= 3.14, no `from __future__ import annotations` (PEP 649; banned via ruff TID251), pattern matching where it fits,
  google-style docstrings without types in `Args` (see `.github/copilot-instructions.md`).
- Ruff with a broad rule set and `preview` formatting, line length 100.
- Optional method arguments are keyword-only. Protocol params are built as pydantic `*Params` models and sent with `dispatch.send_request(method, params)`, responses
  validated with the matching `*Response` model.
- Tests in `tests/`, plain functions (no classes), `asyncio_mode = "auto"`. They never start a
  real `codex` process: they call `client.dispatch._process_message`, `client._handle_notification`,
  replace `client.dispatch.send_request` with a fake, or run `tests/fake_app_server.py` (a
  scripted stdio server, POSIX only) for transport lifecycle tests.

## Specs

`.repodeck.toml` has the upstreams with their pins (`[[watch]]`) and the recurring jobs with their steps
(`[[tasks]]`, e.g. `regen-protocol`): look there before a sync.

| Spec | URL | Targets | Code | Update check |
|---|---|---|---|---|
| Codex app-server protocol (v2 JSON schema) | https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md | codex-cli 0.180.0 (recorded in the `#   codex:` header of `v2_protocol.py`) | `src/codexed/models/v2_protocol.py` (generated), `scripts/generate_codex_reference_models.py`, `src/codexed/client/` | `codex --version` vs. the `#   codex:` header line; https://github.com/openai/codex/releases |

## Pitfalls

- When matching events, use `Event(params=...)`. Strict `extra="forbid"` in tests
  (`CODEXED_STRICT_MODELS=1`, set in `tests/conftest.py`) means test payloads must match the
  schema exactly.
- Models and `codex_event_adapter` use `defer_build=True` (built on first validation), and
  the package `__init__`s declare `__lazy_modules__` (PEP 810, effective on 3.15): on 3.15
  `import codexed` takes ~30 ms (~110 modules); the first use of `CodexClient` or a model
  loads the rest (~1.2 s, ~600 modules, mostly the generated classes and `mcp`, whose
  `__init__` imports its client and server). On 3.14 `import codexed` loads everything (~0.6 s).
- Copier-managed project (`.copier-answers.yml`, template `copier-phil65`): `pyproject.toml`
  structure, workflows, `duties.py`, `mkdocs.yml`, `.pre-commit-config.yaml` come from the
  template. Add dependencies below the `# Only add below (Copier)` markers.
- `openai` is in the `lint` group only for the type-only import of `openai.types.responses` in
  `client/session.py`; it is not a runtime dependency.
- `websockets` is optional (`codexed[websocket]`) and imported lazily in `WebSocketTransport`.
- Pre-commit runs ruff, tombi and ty on every commit and the test suite on push (pre-push
  hook; `prek install` sets up all hook types).
- `uv.lock` is gitignored.
