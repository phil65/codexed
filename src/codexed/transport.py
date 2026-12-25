"""Transport abstractions for the Codex app-server protocol.

Provides a Protocol-based transport interface and concrete implementations:
- StdioTransport: Communicates via subprocess stdin/stdout (default)
- WebSocketTransport: Connects to a remote app-server via WebSocket
"""

import asyncio
import contextlib
import logging
import re
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import anyenv
from stdiorpc import ChannelClosedError, Framing, StdioChannel

from codexed.exceptions import CodexProcessError, TransportClosedError


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from codexed.models import McpServerConfig


logger = logging.getLogger(__name__)
# websockets logs all headers (with the auth token) and the start of all frames at DEBUG.
websocket_logger = logging.getLogger(f"{__name__}.websockets")
websocket_logger.addFilter(lambda record: record.levelno > logging.DEBUG)


STDOUT_LINE_LIMIT = 64 * 1024 * 1024
"""Longest JSON line read from the server's stdout."""
STDERR_TAIL_LINES = 50
"""Last stderr lines kept for the error when the server exits."""

# At the start of the line: an "id" or "method" inside of the result says nothing.
_RESPONSE_ID_RE = re.compile(
    r'\s*\{\s*(?:"jsonrpc"\s*:\s*"[^"]*"\s*,\s*)?"id"\s*:\s*(\d+|"(?:[^"\\]|\\.)*")'
    r'\s*,\s*"(?:result|error)"'
)


def _extract_response_id(preview: bytes) -> int | str | None:
    """Extract the JSON-RPC request ID from the start of a skipped response frame."""
    match = _RESPONSE_ID_RE.match(preview.decode(errors="replace"))
    if match is None:
        return None
    try:
        parsed = anyenv.load_json(match.group(1))
    except Exception:  # noqa: BLE001
        return None
    return parsed if isinstance(parsed, (int, str)) else None


def _preview(raw: str | bytes) -> str:
    return raw.decode(errors="replace") if isinstance(raw, bytes) else raw


def _parse_line(raw: str | bytes) -> dict[str, Any] | None:
    """Parse one JSON-RPC message; None for blank or invalid lines (logged and skipped)."""
    stripped = raw.strip()
    if not stripped or stripped in ("null", b"null"):
        return None
    try:
        message = anyenv.load_json(stripped)
    except Exception:  # noqa: BLE001
        logger.warning("Skipping non-JSON line from the app-server: %.200s", _preview(stripped))
        return None
    if not isinstance(message, dict):
        logger.warning("Skipping non-object JSON from the app-server: %.200s", _preview(stripped))
        return None
    return message


@runtime_checkable
class Transport(Protocol):
    """Abstract transport for bidirectional JSON message exchange."""

    async def start(self) -> None:
        """Open the transport connection."""
        ...

    async def stop(self) -> None:
        """Close the transport connection and release resources."""
        ...

    async def send(self, message: dict[str, Any]) -> None:
        """Send a JSON message over the transport."""
        ...

    async def receive(self) -> dict[str, Any] | None:
        """Receive the next JSON message, or None if the transport is closed."""
        ...

    @property
    def is_connected(self) -> bool:
        """Whether the transport is currently connected."""
        ...


class StdioTransport:
    """Transport that communicates with a Codex app-server subprocess via stdin/stdout."""

    def __init__(
        self,
        command: str,
        profile: str | None = None,
        env_vars: dict[str, str] | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        *,
        max_frame_bytes: int | None = None,
    ) -> None:
        self._command = command
        self._profile = profile
        self._mcp_servers = dict(mcp_servers) if mcp_servers else {}
        self._env_vars = env_vars or {}
        self._max_frame_bytes = max_frame_bytes
        self._active_limit = STDOUT_LINE_LIMIT
        self._on_oversized: Callable[[int | str, str], None] | None = None
        self._channel: StdioChannel | None = None

    def set_on_oversized(self, callback: Callable[[int | str, str], None] | None) -> None:
        """Register a callback notified when a skipped oversized frame carries a response id."""
        self._on_oversized = callback

    @staticmethod
    def _log_stderr(line: str) -> None:
        logger.debug("codex stderr: %s", line)

    def _handle_skipped(self, reason: str, preview: bytes) -> None:
        logger.warning(
            "Skipping %s line from the app-server: %.200s",
            reason,
            preview.decode(errors="replace"),
        )
        if (
            reason == "oversized"
            and self._on_oversized is not None
            and (request_id := _extract_response_id(preview)) is not None
        ):
            msg = (
                f"App-server response for request {request_id!r} exceeded "
                f"the {self._active_limit}-byte line limit"
            )
            self._on_oversized(request_id, msg)

    async def start(self) -> None:
        if self._channel is not None:
            return

        cmd = [self._command, "app-server"]
        if self._profile:
            cmd.extend(["--profile", self._profile])
        for server_name, server_config in self._mcp_servers.items():
            config_str = server_config.to_config_toml(server_name)
            cmd.extend(["--config", config_str])

        # Names only: the config strings contain the headers and env values of the servers.
        logger.info(
            "Starting Codex app-server: %s (profile: %s, MCP servers: %s)",
            self._command,
            self._profile,
            ", ".join(self._mcp_servers) or None,
        )
        limit = self._max_frame_bytes if self._max_frame_bytes is not None else STDOUT_LINE_LIMIT
        self._active_limit = limit
        try:
            self._channel = StdioChannel.spawn(
                cmd,
                env=self._env_vars or None,
                framing=Framing.NDJSON,
                max_frame_bytes=limit,
                max_incoming_bytes=max(64 * 1024 * 1024, limit),
                skip_non_json=True,
                stderr_tail_lines=STDERR_TAIL_LINES,
                on_stderr=self._log_stderr,
                on_skipped=self._handle_skipped,
                kill_on_exit=True,
            )
        except FileNotFoundError as exc:
            raise CodexProcessError(f"Codex binary not found: {self._command}") from exc
        except Exception as exc:
            raise CodexProcessError(f"Failed to start Codex app-server: {exc}") from exc

    @property
    def stderr_tail(self) -> list[str]:
        """Last stderr lines captured from the app-server subprocess."""
        return self._channel.stderr_tail if self._channel is not None else []

    async def close_reason(self) -> str:
        """Describe why the server's stdout closed: exit code and the last stderr lines."""
        channel = self._channel
        if channel is None:
            return "transport stopped"
        if channel.returncode is None:
            with contextlib.suppress(TimeoutError):
                await channel.wait(timeout=2.0)
        code = channel.returncode
        reason = "still running" if code is None else f"exit code {code}"
        if tail := channel.stderr_tail:
            reason += "; stderr:\n" + "\n".join(tail)
        return reason

    async def stop(self) -> None:
        channel = self._channel
        if channel is None:
            return
        self._channel = None
        # Ends the whole process group: also the server's children (MCP servers, tools).
        await channel.close(
            flush_timeout=2.0,
            graceful_timeout=2.0,
            terminate_timeout=5.0,
        )

    async def send(self, message: dict[str, Any]) -> None:
        channel = self._channel
        if channel is None:
            raise TransportClosedError("Not connected to Codex app-server")
        try:
            await channel.send(anyenv.dump_json(message))
        except ChannelClosedError as exc:
            raise TransportClosedError(str(exc)) from exc

    async def receive(self) -> dict[str, Any] | None:
        channel = self._channel
        if channel is None:
            return None
        while True:
            frame = await channel.recv()
            if frame is None:
                return None
            # A non-object JSON value (e.g. an array) must not end the connection: skip it.
            if (message := _parse_line(frame)) is not None:
                return message

    @property
    def is_connected(self) -> bool:
        return self._channel is not None


class WebSocketTransport:
    """Transport that connects to a remote Codex app-server via WebSocket.

    Requires the ``websockets`` package (``pip install codexed[websocket]``).
    """

    def __init__(
        self,
        url: str,
        *,
        auth_token: str | None = None,
        extra_headers: dict[str, str] | None = None,
        max_size: int | None = None,
    ) -> None:
        self._url = url
        self._auth_token = auth_token
        self._extra_headers = extra_headers or {}
        self._max_size = max_size
        self._ws: Any = None
        self._close_reason: str | None = None
        self._writer_lock = asyncio.Lock()

    async def start(self) -> None:
        import websockets

        if self._ws is not None:
            return
        self._close_reason = None
        headers = dict(self._extra_headers)
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"

        try:
            self._ws = await websockets.connect(
                self._url,
                additional_headers=headers,
                logger=websocket_logger,
                max_size=self._max_size,
            )
        except Exception as exc:
            raise CodexProcessError(f"Failed to connect to Codex app-server: {exc}") from exc

    async def close_reason(self) -> str:
        """Describe why the WebSocket connection ended."""
        if self._close_reason:
            return self._close_reason
        if self._ws is None:
            return "transport stopped"
        code = getattr(self._ws, "close_code", None)
        reason = getattr(self._ws, "close_reason", None)
        if code is not None:
            return f"code {code}: {reason}" if reason else f"code {code}"
        return "connection closed"

    async def stop(self) -> None:
        if self._ws is None:
            return
        ws = self._ws
        self._ws = None
        with contextlib.suppress(Exception):
            await ws.close()

    async def send(self, message: dict[str, Any]) -> None:
        if self._ws is None:
            raise TransportClosedError("WebSocket not connected")
        async with self._writer_lock:
            try:
                await self._ws.send(anyenv.dump_json(message))
            except Exception as exc:
                raise TransportClosedError(str(exc)) from exc

    async def receive(self) -> dict[str, Any] | None:
        if self._ws is None:
            return None
        while True:
            try:
                raw: str | bytes = await self._ws.recv()
            except Exception as exc:  # noqa: BLE001
                self._close_reason = str(exc) or type(exc).__name__
                logger.debug("WebSocket closed: %s", exc)
                return None
            if isinstance(raw, bytes):
                raw = raw.decode(errors="replace")
            if (message := _parse_line(raw)) is not None:
                return message

    @property
    def is_connected(self) -> bool:
        return self._ws is not None
