"""Transport abstractions for the Codex app-server protocol.

Provides a Protocol-based transport interface and concrete implementations:
- StdioTransport: Communicates via subprocess stdin/stdout (default)
- WebSocketTransport: Connects to a remote app-server via WebSocket
"""

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import anyenv
from stdiorpc import ChannelClosedError, Framing, StdioChannel

from codexed.exceptions import CodexProcessError, TransportClosedError


if TYPE_CHECKING:
    from collections.abc import Mapping

    from codexed.models import McpServerConfig


logger = logging.getLogger(__name__)
# websockets logs all headers (with the auth token) and the start of all frames at DEBUG.
websocket_logger = logging.getLogger(f"{__name__}.websockets")
websocket_logger.addFilter(lambda record: record.levelno > logging.DEBUG)


STDOUT_LINE_LIMIT = 10 * 1024 * 1024
"""Longest JSON line read from the server's stdout."""
STDERR_TAIL_LINES = 50
"""Last stderr lines kept for the error when the server exits."""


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
    ) -> None:
        self._command = command
        self._profile = profile
        self._mcp_servers = dict(mcp_servers) if mcp_servers else {}
        self._env_vars = env_vars or {}
        self._channel: StdioChannel | None = None

    @staticmethod
    def _log_stderr(line: str) -> None:
        logger.debug("codex stderr: %s", line)

    @staticmethod
    def _log_skipped(reason: str, preview: bytes) -> None:
        logger.warning(
            "Skipping %s line from the app-server: %.200s",
            reason,
            preview.decode(errors="replace"),
        )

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
        try:
            self._channel = StdioChannel.spawn(
                cmd,
                env=self._env_vars or None,
                framing=Framing.NDJSON,
                max_frame_bytes=STDOUT_LINE_LIMIT,
                skip_non_json=True,
                stderr_tail_lines=STDERR_TAIL_LINES,
                on_stderr=self._log_stderr,
                on_skipped=self._log_skipped,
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
    ) -> None:
        self._url = url
        self._auth_token = auth_token
        self._extra_headers = extra_headers or {}
        self._ws: Any = None
        self._writer_lock = asyncio.Lock()

    async def start(self) -> None:
        import websockets

        if self._ws is not None:
            return
        headers = dict(self._extra_headers)
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"

        self._ws = await websockets.connect(
            self._url, additional_headers=headers, logger=websocket_logger
        )

    async def stop(self) -> None:
        if self._ws is None:
            return
        with contextlib.suppress(Exception):
            await self._ws.close()
        self._ws = None

    async def send(self, message: dict[str, Any]) -> None:
        if self._ws is None:
            raise TransportClosedError("WebSocket not connected")
        async with self._writer_lock:
            await self._ws.send(anyenv.dump_json(message))

    async def receive(self) -> dict[str, Any] | None:
        if self._ws is None:
            return None
        while True:
            try:
                raw: str | bytes = await self._ws.recv()
            except Exception as exc:  # noqa: BLE001
                logger.debug("WebSocket closed: %s", exc)
                return None
            if isinstance(raw, bytes):
                raw = raw.decode(errors="replace")
            if (message := _parse_line(raw)) is not None:
                return message

    @property
    def is_connected(self) -> bool:
        return self._ws is not None
