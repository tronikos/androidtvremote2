"""Remote protocol with an Android TV."""

# Based on:
# https://github.com/louis49/androidtv-remote/tree/main/src/remote
# https://github.com/farshid616/Android-TV-Remote-Controller-Python/blob/main/sending_keys.py

from __future__ import annotations

import asyncio
from enum import IntFlag
from typing import TYPE_CHECKING, Any

from google.protobuf import text_format
from google.protobuf.message import DecodeError

from .base import ProtobufProtocol
from .const import LOGGER
from .exceptions import ConnectionClosed, PushToTalkNotEnabled, VoiceSessionInProgress
from .remotemessage_pb2 import (
    RemoteDirection,
    RemoteEditInfo,
    RemoteError,
    RemoteImeBatchEdit,
    RemoteImeObject,
    RemoteKeyCode,
    RemoteMessage,
    RemoteVoiceEnd,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .model import DeviceInfo, VolumeInfo

LOG_PING_REQUESTS = False
ERROR_SUGGESTION_MSG = (
    "Try clearing the storage of the Android TV Remote Service system app. "
    "On the Android TV device, go to Settings > Apps > See all apps > Show system apps. "
    "Then, select Android TV Remote Service > Storage > Clear data/storage."
)
KEYCODE_PREFIX = "KEYCODE_"
TEXT_PREFIX = "text:"

# Timeout in seconds to wait for `remote_voice_begin` after sending KEYCODE_SEARCH.
VOICE_SESSION_TIMEOUT = 2.0
# Milliseconds of audio in one `remote_voice_payload` message, unless a chunk size is given. The device
# takes any even size and handles each message as it arrives, dropping an odd last byte. Smaller
# messages mean less delay, larger ones fewer messages. 100 ms is the frame size Google recommends for
# streaming speech recognition as a tradeoff between latency and efficiency
# (https://docs.cloud.google.com/speech-to-text/docs/best-practices), within the 50 to 200 ms that
# Amazon Transcribe recommends (https://docs.aws.amazon.com/transcribe/latest/dg/streaming.html).
# Audio that does not fill a message waits for more, or for the end of the session.
VOICE_CHUNK_MS = 100
# The most bytes of audio in one `remote_voice_payload` message. The device closes the connection when
# a message is too large, for example a whole WAV file in one message; 20 KiB is known to work.
VOICE_CHUNK_MAX_SIZE = 20 * 1024
# Sample rates in Hz the device takes for voice audio: 48000 must be a multiple of the rate.
VOICE_SAMPLE_RATES = (8000, 12000, 16000, 24000, 48000)
# Sample rates in Hz the device takes for push-to-talk: 16000 must be a multiple of the rate.
VOICE_PUSH_TO_TALK_SAMPLE_RATES = (8000, 16000)
# Default sample rate in Hz of voice audio.
VOICE_SAMPLE_RATE = 8000
# RemoteError.code: the device could not start a push-to-talk session and ended it.
_ERROR_PUSH_TO_TALK_REJECTED = 8
# android.media.AudioFormat.CHANNEL_IN_MONO, the channel configuration of voice audio.
_VOICE_CHANNEL_IN_MONO = 16
# android.media.AudioFormat.ENCODING_PCM_16BIT, the format of voice audio.
_VOICE_ENCODING_PCM_16BIT = 2


class Feature(IntFlag):
    """Supported features."""

    PING = 2**0
    KEY = 2**1
    IME = 2**2
    VOICE = 2**3
    """Enables remote_voice_begin after sending KEYCODE_SEARCH"""
    PTT_ASSISTANT = 2**4
    """Push-to-talk: the client begins a voice session of its own, without a key press"""
    UNKNOWN_1 = 2**4
    """Former name of PTT_ASSISTANT"""
    POWER = 2**5
    VOLUME = 2**6
    APP_LINK = 2**9


class RemoteProtocol(ProtobufProtocol):
    """Implement remote protocol with an Android TV.

    Messages transmitted between client and server are of type RemoteMessage, see remotemessage.proto.
    Protocol is described in
    https://github.com/Aymkdn/assistant-freebox-cloud/wiki/Google-TV-(aka-Android-TV)-Remote-Control-(v2)
    """

    def __init__(
        self,
        on_con_lost: asyncio.Future[Exception | None],
        on_remote_started: asyncio.Future[bool],
        on_is_on_updated: Callable[[bool], None],
        on_current_app_updated: Callable[[str], None],
        on_volume_info_updated: Callable[[VolumeInfo], None],
        loop: asyncio.AbstractEventLoop,
        enable_ime: bool,
        enable_voice: bool,
        *,
        enable_push_to_talk: bool = False,
    ) -> None:
        """Initialize.

        :param on_con_lost: callback for when the connection is lost or closed.
        :param on_remote_started: callback for when the Android TV is ready to receive commands.
        :param on_is_on_updated: callback for when is_on is updated.
        :param on_current_app_updated: callback for when current_app is updated.
        :param on_volume_info_updated: callback for when volume_info is updated.
        :param loop: event loop.
        :param enable_ime: Needed for getting current_app.
               Disable for devices that show 'Use keyboard on mobile device screen'.
        :param enable_voice: Enable sending voice commands to the device.
        :param enable_push_to_talk: Enable push-to-talk voice sessions, which the client begins
               without a key press. Implies enable_voice.
        """
        super().__init__(on_con_lost)
        self._on_remote_started = on_remote_started
        self._on_is_on_updated = on_is_on_updated
        self._on_current_app_updated = on_current_app_updated
        self._on_volume_info_updated = on_volume_info_updated
        self._active_features = (
            Feature.PING
            | Feature.KEY
            | Feature.POWER
            | Feature.VOLUME
            | Feature.APP_LINK
            | (Feature.IME if enable_ime else 0)
            | (Feature.VOICE if enable_voice or enable_push_to_talk else 0)
            | (Feature.PTT_ASSISTANT if enable_push_to_talk else 0)
        )
        self.is_on = False
        self.current_app = ""
        self.device_info: DeviceInfo | None = None
        self.volume_info: VolumeInfo | None = None
        self.ime_counter: int = 0
        self.ime_field_counter: int = 0
        self._has_ime_counter = False
        self._has_ime_field_counter = False
        self._loop = loop
        self._idle_disconnect_task: asyncio.Task[None] | None = None
        self._reset_idle_disconnect_task()
        self._voice_starting = False
        self._voice_session_id: int | None = None
        self._voice_buffer = bytearray()
        self._voice_chunk_size = 0
        self._on_voice_begin: asyncio.Future[int] | None = None
        # Push-to-talk sessions have negative ids: -1, -2, and so on.
        self._next_push_to_talk_id = -1

    def connection_lost(self, exc: Exception | None) -> None:
        """Cancel the idle disconnect task and drop any voice session."""
        self._voice_buffer.clear()
        self._cancel_idle_disconnect_task()
        self._voice_session_id = None
        super().connection_lost(exc)

    def close(self) -> None:
        """Close the connection and stop the idle disconnect task."""
        self._cancel_idle_disconnect_task()
        if self.transport and not self.transport.is_closing():
            self.transport.close()

    @property
    def is_voice_enabled(self) -> bool:
        """Voice commands enabled.

        Determined from requested features at initialization and the supported features on the
        device.
        """
        return self._active_features & Feature.VOICE == Feature.VOICE

    @property
    def is_push_to_talk_enabled(self) -> bool:
        """Push-to-talk voice sessions enabled.

        Determined from requested features at initialization and the supported features on the
        device. Not every device offers push-to-talk.
        """
        ptt = Feature.VOICE | Feature.PTT_ASSISTANT
        return self._active_features & ptt == ptt

    def is_voice_session_open(self, session_id: int) -> bool:
        """Whether the voice session is open: begun, and neither ended nor dropped with the connection.

        :param session_id: The voice session id.
        """
        return self._voice_session_id is not None and self._voice_session_id == session_id

    def send_key_command(self, key_code: int | str, direction: int | str = RemoteDirection.SHORT) -> None:
        """Send a key press to Android TV.

        This does not block; it buffers the data and arranges for it to be sent out asynchronously.

        :param key_code: int (e.g. 26) or str (e.g. "KEYCODE_POWER" or just "POWER") from the enum
                         RemoteKeyCode in remotemessage.proto or str prefixed with "text:" to pass
                         to send_text. Key codes and directions are case insensitive.
        :param direction: "SHORT" (default) or "START_LONG" or "END_LONG".
        :raises ValueError: if key_code in str or direction isn't known.
        """
        self._reset_idle_disconnect_task()
        msg = RemoteMessage()
        if isinstance(key_code, str):
            if key_code.lower().startswith(TEXT_PREFIX):
                return self.send_text(key_code[len(TEXT_PREFIX) :])
            key_code = key_code.upper()
            if not key_code.startswith(KEYCODE_PREFIX):
                key_code = KEYCODE_PREFIX + key_code
            key_code = RemoteKeyCode.Value(key_code)
        if isinstance(direction, str):
            direction = RemoteDirection.Value(direction.upper())
        msg.remote_key_inject.key_code = key_code  # type: ignore[assignment]
        msg.remote_key_inject.direction = direction  # type: ignore[assignment]
        self._send_message(msg)
        return None

    def send_text(self, text: str) -> None:
        """Send a text string to Android TV via the input method.

        The text is inserted at the cursor, which is left after it: `start` and `end` are the text's length.
        `ime_counter` and `ime_field_counter` come from the focused field's status (`remote_ime_key_inject`
        and `remote_ime_show_request`), falling back to `remote_ime_batch_edit` when the key inject carries
        no counter.

        :param text: The text string to be sent.
        """
        if not text:
            raise ValueError("Text cannot be empty")

        self._reset_idle_disconnect_task()
        msg = RemoteMessage()
        ime_object = RemoteImeObject(start=len(text), end=len(text), value=text)
        edit_info = RemoteEditInfo(insert=1, text_field_status=ime_object)
        batch_edit = RemoteImeBatchEdit(
            ime_counter=self.ime_counter,
            field_counter=self.ime_field_counter,
            edit_info=[edit_info],
        )
        msg.remote_ime_batch_edit.CopyFrom(batch_edit)
        self._send_message(msg)

    def send_launch_app_command(self, app_link: str) -> None:
        """Launch an app on Android TV.

        This does not block; it buffers the data and arranges for it to be sent out asynchronously.
        """
        self._reset_idle_disconnect_task()
        msg = RemoteMessage()
        msg.remote_app_link_launch_request.app_link = app_link
        self._send_message(msg)

    async def start_voice(
        self,
        timeout: float = VOICE_SESSION_TIMEOUT,
        *,
        sample_rate: int = VOICE_SAMPLE_RATE,
        push_to_talk: bool = False,
        chunk_size: int | None = None,
    ) -> int:
        """Initiate a voice session and return the session id when ready.

        Sends ``KEYCODE_SEARCH`` and waits for ``remote_voice_begin``. Also sends the
        initial ``remote_voice_begin`` message back to the device, as required by the
        protocol, with the audio configuration: 16-bit PCM, mono, at ``sample_rate``.
        The caller can then start streaming audio chunks.

        With ``push_to_talk``, no key is sent and nothing is awaited: the client begins a session of
        its own with a negative session id, and the device starts listening. The device does not
        confirm it; if it cannot start the session, it ends it.

        The session stays open until :meth:`end_voice` is called for it or the device ends it,
        and only one session can be open at a time.

        :param timeout: Optional timeout in seconds for session readiness. Defaults to 2 seconds.
        :param sample_rate: Sample rate in Hz of the audio: 8000, 12000, 16000, 24000 or 48000.
            Push-to-talk takes 8000 or 16000. Defaults to 8000.
        :param push_to_talk: Begin a push-to-talk session instead of sending ``KEYCODE_SEARCH``.
        :param chunk_size: Bytes of audio in one message to the device: a positive even number up to
            ``VOICE_CHUNK_MAX_SIZE`` (20 KiB). Defaults to ``VOICE_CHUNK_MS`` (100 ms) of audio at the
            sample rate, 3200 bytes at 16 kHz.
        :raises ValueError: If the sample rate is not one of ``VOICE_SAMPLE_RATES``, or for
            push-to-talk of ``VOICE_PUSH_TO_TALK_SAMPLE_RATES``, or if the chunk size is not a
            positive even number up to ``VOICE_CHUNK_MAX_SIZE``.
        :raises ConnectionClosed: If the connection is lost.
        :raises VoiceSessionInProgress: If a voice session is already in progress.
        :raises PushToTalkNotEnabled: For push-to-talk, if it is not enabled.
        :raises asyncio.TimeoutError: If the operation times out.
        :return: The voice session id, which must be used in later calls to ``send_voice_chunk``.
        """
        rates = VOICE_PUSH_TO_TALK_SAMPLE_RATES if push_to_talk else VOICE_SAMPLE_RATES
        if sample_rate not in rates:
            raise ValueError(f"Unsupported voice sample rate {sample_rate}, use one of {rates}")
        if chunk_size is None:
            # 16-bit samples: an even number of bytes, as every sample rate is a multiple of 1000.
            chunk_size = sample_rate * 2 * VOICE_CHUNK_MS // 1000
        elif chunk_size <= 0 or chunk_size % 2 or chunk_size > VOICE_CHUNK_MAX_SIZE:
            raise ValueError(
                f"Unsupported voice chunk size {chunk_size}, use a positive even number of bytes up to {VOICE_CHUNK_MAX_SIZE}"
            )

        if self.transport is None or self.transport.is_closing():
            raise ConnectionClosed("Connection has been lost")

        if self._voice_starting or self._voice_session_id is not None:
            raise VoiceSessionInProgress("Voice session already in progress")

        if push_to_talk:
            return self._begin_push_to_talk(sample_rate, chunk_size)

        self._voice_starting = True
        self._on_voice_begin = self._loop.create_future()
        try:
            self.send_key_command(RemoteKeyCode.KEYCODE_SEARCH)
            session_id = await self._async_wait_for_future_or_con_lost(self._on_voice_begin, timeout)
            if session_id is None:
                raise ConnectionClosed("No voice session available")

            return self._begin_voice(int(session_id), sample_rate, chunk_size)
        finally:
            self._voice_starting = False
            self._on_voice_begin = None

    def _begin_push_to_talk(self, sample_rate: int, chunk_size: int) -> int:
        """Begin a push-to-talk session with the next negative session id."""
        if not self.is_push_to_talk_enabled:
            raise PushToTalkNotEnabled("Push-to-talk is not enabled")
        session_id = self._next_push_to_talk_id
        self._next_push_to_talk_id = session_id - 1 if session_id > -(2**31) else -1
        return self._begin_voice(session_id, sample_rate, chunk_size)

    def _begin_voice(self, session_id: int, sample_rate: int, chunk_size: int) -> int:
        """Send remote_voice_begin with the audio configuration and open the session."""
        begin = RemoteMessage()
        begin.remote_voice_begin.session_id = session_id
        begin.remote_voice_begin.sample_rate = sample_rate
        begin.remote_voice_begin.channel_config = _VOICE_CHANNEL_IN_MONO
        begin.remote_voice_begin.audio_format = _VOICE_ENCODING_PCM_16BIT
        self._send_message(begin)
        self._reset_idle_disconnect_task()
        self._voice_buffer.clear()
        self._voice_chunk_size = chunk_size
        self._voice_session_id = session_id
        return session_id

    def send_voice_chunk(self, chunk: bytes, session_id: int) -> bool:
        """Send a chunk of PCM audio for the active voice session.

        The audio is sent unchanged in messages of the session's chunk size. Audio that does not
        fill a message waits for the next call, or for :meth:`end_voice`, which sends the rest in
        whole samples. The device takes it for the open voice session: the messages carry no session id.

        :param chunk: The PCM audio data chunk to be sent, of any length.
        :param session_id: The voice session id.
        :raises ConnectionClosed: If the connection is lost.
        :return: False if the session is not open, for example because the device ended it.
            Nothing is sent then.
        """
        if self.transport is None or self.transport.is_closing():
            raise ConnectionClosed("Connection has been lost")

        if session_id != self._voice_session_id:
            LOGGER.debug("Not sending audio: voice session %d is not open", session_id)
            return False

        self._voice_buffer += chunk
        size = self._voice_chunk_size
        while len(self._voice_buffer) >= size:
            self._send_voice_payload(bytes(self._voice_buffer[:size]))
            del self._voice_buffer[:size]
        return True

    def end_voice(self, session_id: int) -> None:
        """End the specified voice session.

        Audio still waiting to fill a message is sent first, in whole samples. Ending a session
        that is not open, for example because the device ended it, does nothing.

        :param session_id: The voice session id.
        """
        if session_id != self._voice_session_id:
            LOGGER.debug("Not ending voice session %d: not open", session_id)
            return
        rest = len(self._voice_buffer) & ~1  # whole 16-bit samples only
        if rest:
            self._send_voice_payload(bytes(self._voice_buffer[:rest]))
        self._voice_buffer.clear()
        end = RemoteMessage()
        end.remote_voice_end.session_id = session_id
        self._send_message(end)
        self._reset_idle_disconnect_task()
        self._voice_session_id = None

    def _send_voice_payload(self, payload: bytes) -> None:
        """Send one message of raw audio."""
        msg = RemoteMessage()
        msg.remote_voice_payload = payload
        self._send_message(msg, False)  # disable logging of voice data
        self._reset_idle_disconnect_task()

    def _handle_message(self, raw_msg: bytes) -> None:  # noqa: PLR0912,PLR0915
        """Handle a message from the server."""
        self._reset_idle_disconnect_task()
        msg = RemoteMessage()
        try:
            msg.ParseFromString(raw_msg)
        except DecodeError as exc:
            LOGGER.debug("Couldn't parse as RemoteMessage. %s", exc)
            return
        if LOG_PING_REQUESTS or not msg.HasField("remote_ping_request"):
            LOGGER.debug("Received: %s", text_format.MessageToString(msg, as_one_line=True))

        new_msg = RemoteMessage()
        log_send = True

        if msg.HasField("remote_configure"):
            cfg = msg.remote_configure
            self.device_info = {
                "manufacturer": cfg.device_info.vendor,
                "model": cfg.device_info.model,
                "sw_version": cfg.device_info.app_version,
            }
            supported_features = Feature(cfg.code1)
            LOGGER.debug("Device supports: %s", [supported_features])
            if Feature.KEY not in supported_features:
                LOGGER.error("Device doesn't support sending keys. %s", ERROR_SUGGESTION_MSG)
            if Feature.APP_LINK not in supported_features:
                LOGGER.error("Device doesn't support sending app links. %s", ERROR_SUGGESTION_MSG)
            self._active_features &= supported_features
            new_msg.remote_configure.code1 = self._active_features.value
            new_msg.remote_configure.device_info.unknown1 = 1
            new_msg.remote_configure.device_info.unknown2 = "1"
            new_msg.remote_configure.device_info.package_name = "atvremote"
            new_msg.remote_configure.device_info.app_version = "1.0.0"
        elif msg.HasField("remote_set_active"):
            new_msg.remote_set_active.active = self._active_features
        elif msg.HasField("remote_ime_key_inject"):
            inject = msg.remote_ime_key_inject
            self.current_app = inject.app_info.app_package
            self._on_current_app_updated(self.current_app)
            self.ime_counter = inject.app_info.counter
            self.ime_field_counter = inject.text_field_status.counter_field
            self._has_ime_counter = bool(self.ime_counter)
            self._has_ime_field_counter = bool(self.ime_field_counter)
        elif msg.HasField("remote_ime_show_request"):
            if msg.remote_ime_show_request.HasField("remote_text_field_status"):
                self.ime_field_counter = msg.remote_ime_show_request.remote_text_field_status.counter_field
                self._has_ime_field_counter = True
        elif msg.HasField("remote_ime_batch_edit"):
            if not self._has_ime_counter:
                self.ime_counter = msg.remote_ime_batch_edit.ime_counter
            if not self._has_ime_field_counter:
                self.ime_field_counter = msg.remote_ime_batch_edit.field_counter
        elif msg.HasField("remote_set_volume_level"):
            self.volume_info = {
                "level": msg.remote_set_volume_level.volume_level,
                "max": msg.remote_set_volume_level.volume_max,
                "muted": msg.remote_set_volume_level.volume_muted,
            }
            self._on_volume_info_updated(self.volume_info)
        elif msg.HasField("remote_start"):
            if not self._on_remote_started.done():
                self._on_remote_started.set_result(True)
            self.is_on = msg.remote_start.started
            self._on_is_on_updated(self.is_on)
        elif msg.HasField("remote_ping_request"):
            new_msg.remote_ping_response.val1 = msg.remote_ping_request.val1
            log_send = LOG_PING_REQUESTS
        elif msg.HasField("remote_error"):
            self._handle_error(msg.remote_error)
        elif msg.HasField("remote_voice_begin"):
            if self._on_voice_begin and not self._on_voice_begin.done():
                self._on_voice_begin.set_result(msg.remote_voice_begin.session_id)
            else:
                LOGGER.debug("Ignoring remote_voice_begin: no client request available")
        elif msg.HasField("remote_voice_payload"):
            self._handle_voice_end(msg.remote_voice_payload)
        else:
            LOGGER.debug("Unhandled: %s", text_format.MessageToString(msg, as_one_line=True))

        if new_msg != RemoteMessage():
            self._send_message(new_msg, log_send)

    def _handle_error(self, error: RemoteError) -> None:
        """Handle an error of the device.

        Code 8 ends the open push-to-talk session; the connection stays. If the error carries the
        ``remote_voice_begin`` it is about, only the session with that id is ended, so that a late
        error for an earlier session does not end a newer one. The device closes the connection
        after any other code.
        """
        session_id = self._voice_session_id
        if error.code == _ERROR_PUSH_TO_TALK_REJECTED and session_id is not None and session_id < 0:
            if error.HasField("message") and error.message.HasField("remote_voice_begin"):
                rejected = error.message.remote_voice_begin.session_id
                if rejected != session_id:
                    LOGGER.debug("Ignoring the rejection of push-to-talk session %d: session %d is open", rejected, session_id)
                    return
            LOGGER.warning("The device could not start push-to-talk session %d", session_id)
            self._voice_session_id = None
            self._voice_buffer.clear()
            return
        LOGGER.error(
            "Received an error from the device: %s",
            text_format.MessageToString(error, as_one_line=True),
        )

    def _handle_voice_end(self, payload: bytes) -> None:
        """Handle the end of a voice session by the device.

        The device sends ``remote_voice_payload`` with a ``RemoteVoiceEnd`` when it stopped
        listening or did not accept the session id.
        """
        end = RemoteVoiceEnd()
        try:
            end.ParseFromString(payload)
        except DecodeError as exc:
            LOGGER.debug("Couldn't parse remote_voice_payload as RemoteVoiceEnd. %s", exc)
            return
        if self._voice_session_id is not None and self._voice_session_id == end.session_id:
            LOGGER.debug("Voice session %d ended by the device", end.session_id)
            self._voice_session_id = None
            self._voice_buffer.clear()
        else:
            LOGGER.debug("Ignoring end of voice session %d: not the open session", end.session_id)

    def _cancel_idle_disconnect_task(self) -> None:
        if self._idle_disconnect_task is not None:
            self._idle_disconnect_task.cancel()
            self._idle_disconnect_task = None

    def _reset_idle_disconnect_task(self) -> None:
        self._cancel_idle_disconnect_task()
        if self.transport is not None and self.transport.is_closing():
            # Don't keep a task alive for a connection that is going away.
            return
        self._idle_disconnect_task = self._loop.create_task(self._async_idle_disconnect())

    async def _async_idle_disconnect(self) -> None:
        # Disconnect if there is no message from the server or client within
        # 16 seconds. Server pings every 5 seconds if there is no command sent.
        # This is similar to the server behavior that closes connections after 3
        # unanswered pings.
        await asyncio.sleep(16)
        LOGGER.debug("Closing idle connection")
        if self.transport and not self.transport.is_closing():
            self.transport.close()
        if not self.on_con_lost.done():
            self.on_con_lost.set_result(Exception("Closed idle connection"))

    async def _async_wait_for_future_or_con_lost(self, future: asyncio.Future[Any], timeout: float) -> Any:
        """Wait for the future to finish, connection to be lost, or timeout occurs.

        :param future: The future to wait for.
        :param timeout: Timeout in seconds.

        :raises ConnectionClosed: If the connection is lost or the future has an exception.
        :raises asyncio.TimeoutError: If timeout is reached before completion.
        """
        tasks = {self.on_con_lost, future}

        done, _pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)

        # Check if timeout occurred (no tasks completed)
        if not done:
            if not future.done():
                future.cancel()
            LOGGER.debug("Timeout reached after %s seconds", timeout)
            raise asyncio.TimeoutError(f"Operation timed out after {timeout} seconds")

        # Check if future completed successfully
        if future.done():
            if future.exception():
                raise ConnectionClosed("Waiting for future failed") from future.exception()
            return future.result()

        raise ConnectionClosed("Connection has been lost")
