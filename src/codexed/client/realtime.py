"""Realtime voice session — async context manager for thread-scoped realtime."""

import asyncio
from collections import deque
import logging
from typing import TYPE_CHECKING, Any, Self, TypedDict, Unpack

from codexed.exceptions import RealtimeError
from codexed.models import (
    ThreadRealtimeAppendAudioParams,
    ThreadRealtimeAppendSpeechParams,
    ThreadRealtimeAppendTextParams,
    ThreadRealtimeAudioChunk,
    ThreadRealtimeClosedMessage,
    ThreadRealtimeErrorMessage,
    ThreadRealtimeSdpMessage,
    ThreadRealtimeStartedMessage,
    ThreadRealtimeStartParams,
    ThreadRealtimeStopParams,
    WebrtcThreadRealtimeStartTransport,
)


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import TracebackType

    from codexed.client import CodexClient
    from codexed.models import (
        CodexEvent,
        CodexResponseHandoffMode,
        ConversationTextRole,
        RealtimeConversationVersion,
        RealtimeOutputModality,
        RealtimeVoicesList,
        ThreadRealtimeInitialItem,
        ThreadRealtimeStartTransport,
    )

logger = logging.getLogger(__name__)

DEFAULT_START_TIMEOUT = 45.0
"""Seconds ``__aenter__`` waits for ``thread/realtime/started`` (and the SDP answer)."""
STOP_TIMEOUT = 10.0
"""Seconds ``__aexit__`` waits for ``thread/realtime/closed`` after the stop request.

The app-server sends none for a stop it can't complete or one made while the session
is already closing.
"""


class _EventQueue(asyncio.Queue["CodexEvent | None"]):
    """Tells when its last event was put, without taking it away from the reader."""

    def __init__(self) -> None:
        super().__init__()
        self.ended = asyncio.Event()

    def _put(self, item: CodexEvent | None) -> None:
        super()._put(item)
        if item is None or isinstance(item, ThreadRealtimeClosedMessage):
            self.ended.set()


class RealtimeStartOptions(TypedDict, total=False):
    """Optional ``thread/realtime/start`` settings (all EXPERIMENTAL in Codex).

    Omitted keys are not sent, so the app-server's configured defaults apply.
    """

    version: RealtimeConversationVersion
    """Realtime protocol version for this session (``v3`` for WebRTC voice)."""
    model: str
    """Realtime model override for this session."""
    voice_session_id: str
    """Client-generated product voice session id (distinct from the realtime session id)."""
    include_startup_context: bool
    """``False`` starts without Codex's startup context."""
    initial_items: list[ThreadRealtimeInitialItem]
    """Role-bearing text items for the initial history (v3 only)."""
    realtime_start_instructions: str
    """Developer instructions for the backing Codex model when the session starts."""
    realtime_end_instructions: str
    """Developer instructions for the backing Codex model when the session ends."""
    client_managed_handoffs: bool
    """Leave Codex response handoffs to the client instead of forwarding them."""
    delegation_ack_filler: bool
    """Whether a v3 delegation produces an acknowledgement filler."""
    backend_reasoning_status: bool
    """Relay public reasoning summaries as quiet context for v3 delegations."""
    codex_responses_as_items: bool
    """Send automatic Codex responses as conversation items instead of handoff appends."""
    codex_response_item_prefix: str
    """Prefix for automatic Codex response items (with ``codex_responses_as_items``)."""
    codex_response_handoff_mode: CodexResponseHandoffMode
    """How automatic Codex responses are routed in v3 sessions."""
    codex_response_handoff_channel_prefixes: dict[str, Any]
    """Channel prefix overrides by ``analysis``, ``commentary`` or ``final``."""
    flush_transcript_tail_on_session_end: bool
    """Route a transcript tail left at session end through Codex."""


class RealtimeSession:
    """Async context manager for a thread-scoped realtime voice session.

    Entering sends ``thread/realtime/start`` and waits for
    ``thread/realtime/started``; with a WebRTC transport it also waits for the
    SDP answer (``thread/realtime/sdp``), available as :attr:`sdp_answer`.
    A ``thread/realtime/error`` (or the session closing) before that raises
    :class:`~codexed.RealtimeError`. Events that arrive while starting are kept
    and yielded first when iterating. Exiting sends ``thread/realtime/stop``; a task that
    iterates meanwhile gets the remaining events, then its iteration ends.
    """

    def __init__(
        self,
        client: CodexClient,
        thread_id: str,
        output_modality: RealtimeOutputModality,
        prompt: str | None = None,
        *,
        realtime_session_id: str | None = None,
        transport: ThreadRealtimeStartTransport | None = None,
        start_timeout: float | None = DEFAULT_START_TIMEOUT,
        **options: Unpack[RealtimeStartOptions],
    ) -> None:
        self._client = client
        self._thread_id = thread_id
        self._session_id = realtime_session_id
        self._queue = _EventQueue()
        self._pending: deque[CodexEvent] = deque()
        self._closed = False
        self._queue_key = f"realtime:{thread_id}"
        self._start_timeout = start_timeout
        self._params = ThreadRealtimeStartParams(
            thread_id=thread_id,
            output_modality=output_modality,
            prompt=prompt,
            realtime_session_id=realtime_session_id,
            transport=transport,
            **options,
        )
        self._version: RealtimeConversationVersion | None = None
        self._sdp_answer: str | None = None

    @property
    def thread_id(self) -> str:
        return self._thread_id

    @property
    def realtime_session_id(self) -> str | None:
        return self._session_id

    @property
    def version(self) -> RealtimeConversationVersion | None:
        """Protocol version the server started (from ``thread/realtime/started``)."""
        return self._version

    @property
    def sdp_answer(self) -> str | None:
        """Remote SDP answer of a WebRTC session (``None`` for other transports).

        Pass it to the WebRTC peer that made the offer (``setRemoteDescription``);
        audio then flows between that peer and OpenAI directly.
        """
        return self._sdp_answer

    @property
    def start_params(self) -> ThreadRealtimeStartParams:
        """The ``thread/realtime/start`` parameters this session sends."""
        return self._params

    def _unregister_queue(self) -> None:
        if self._client._realtime_queues.get(self._queue_key) is self._queue:
            del self._client._realtime_queues[self._queue_key]

    async def __aenter__(self) -> Self:
        if self._queue_key in self._client._realtime_queues:
            msg = f"a realtime session is already open on thread {self._thread_id}"
            raise RealtimeError(msg, thread_id=self._thread_id)
        self._client._realtime_queues[self._queue_key] = self._queue
        try:
            try:
                await self._client.dispatch.send_request("thread/realtime/start", self._params)
            except asyncio.CancelledError:  # Codex starts the session all the same
                await self._stop_quietly()
                raise
            try:
                async with asyncio.timeout(self._start_timeout):
                    await self._wait_started()
            except BaseException:  # also when cancelled
                await self._stop_quietly()  # don't leave a half-started session on the thread
                raise
        except BaseException:
            self._unregister_queue()
            raise
        return self

    async def _stop_quietly(self) -> None:
        params = ThreadRealtimeStopParams(thread_id=self._thread_id)
        try:
            async with asyncio.timeout(STOP_TIMEOUT):
                await self._client.dispatch.send_request("thread/realtime/stop", params)
        except Exception:
            logger.debug("Error stopping a realtime session that failed to start", exc_info=True)

    async def _wait_started(self) -> None:
        wants_sdp = isinstance(self._params.transport, WebrtcThreadRealtimeStartTransport)
        started = False
        while not started or (wants_sdp and self._sdp_answer is None):
            event = await self._queue.get()
            match event:
                case ThreadRealtimeStartedMessage(params=params):
                    started = True
                    self._session_id = params.realtime_session_id or self._session_id
                    self._version = params.version
                case ThreadRealtimeSdpMessage(params=params):
                    self._sdp_answer = params.sdp
                case ThreadRealtimeErrorMessage(params=params):
                    raise RealtimeError(params.message, thread_id=self._thread_id)
                case ThreadRealtimeClosedMessage(params=params):
                    reason = params.reason or "no reason given"
                    msg = f"realtime session closed while starting: {reason}"
                    raise RealtimeError(msg, thread_id=self._thread_id)
                case None:
                    msg = "transport closed while starting the realtime session"
                    raise RealtimeError(msg, thread_id=self._thread_id)
                case _:
                    self._pending.append(event)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if (
                not self._closed
                and self._client._realtime_queues.get(self._queue_key) is self._queue
            ):
                params = ThreadRealtimeStopParams(thread_id=self._thread_id)
                await self._client.dispatch.send_request("thread/realtime/stop", params)
                # Bounded: the closed notification may never come. The events are left to a task
                # that still iterates.
                async with asyncio.timeout(STOP_TIMEOUT):
                    await self._queue.ended.wait()
        except Exception:
            logger.debug("Error during realtime cleanup", exc_info=True)
        finally:
            self._unregister_queue()
            self._queue.put_nowait(None)  # ends the iteration if there was no closed event

    def __aiter__(self) -> AsyncIterator[CodexEvent]:
        return self

    async def __anext__(self) -> CodexEvent:
        if self._closed:
            raise StopAsyncIteration
        event = self._pending.popleft() if self._pending else await self._queue.get()
        if event is None or isinstance(event, ThreadRealtimeClosedMessage):
            self._closed = True
            self._unregister_queue()
            if isinstance(event, ThreadRealtimeClosedMessage):
                return event
            raise StopAsyncIteration
        return event

    async def send_text(self, text: str, *, role: ConversationTextRole | None = None) -> None:
        """Send text input to the realtime session.

        Args:
            text: The text to append.
            role: Conversation role of the text (the server defaults to ``user``).
        """
        params = ThreadRealtimeAppendTextParams(thread_id=self._thread_id, text=text)
        if role is not None:
            params.role = role
        await self._client.dispatch.send_request("thread/realtime/appendText", params)

    async def send_speech(self, text: str) -> None:
        """Append text for the realtime model to speak (``thread/realtime/appendSpeech``)."""
        params = ThreadRealtimeAppendSpeechParams(thread_id=self._thread_id, text=text)
        await self._client.dispatch.send_request("thread/realtime/appendSpeech", params)

    async def list_voices(self) -> RealtimeVoicesList:
        """List available voices (same as :meth:`CodexClient.realtime_list_voices`)."""
        return await self._client.realtime_list_voices()

    async def send_audio(
        self,
        data: str,
        *,
        sample_rate: int = 24_000,
        num_channels: int = 1,
        samples_per_channel: int | None = None,
        item_id: str | None = None,
    ) -> None:
        """Send an audio chunk to the realtime session.

        Args:
            data: Base64-encoded audio data.
            sample_rate: Audio sample rate in Hz.
            num_channels: Number of audio channels.
            samples_per_channel: Number of samples per channel.
            item_id: Optional item ID for the audio chunk.
        """
        params = ThreadRealtimeAppendAudioParams(
            thread_id=self._thread_id,
            audio=ThreadRealtimeAudioChunk(
                data=data,
                sample_rate=sample_rate,
                num_channels=num_channels,
                samples_per_channel=samples_per_channel,
                item_id=item_id,
            ),
        )
        await self._client.dispatch.send_request("thread/realtime/appendAudio", params)

    def __repr__(self) -> str:
        state = "closed" if self._closed else "active"
        return (
            f"RealtimeSession(thread_id={self._thread_id!r}, "
            f"realtime_session_id={self._session_id!r}, {state})"
        )
