"""High-level voice streaming session wrapper."""

from __future__ import annotations

from typing import TYPE_CHECKING

from androidtvremote2.const import LOGGER
from androidtvremote2.remote import VOICE_SAMPLE_RATE

if TYPE_CHECKING:
    from types import TracebackType

    from androidtvremote2.remote import RemoteProtocol


class VoiceStream:
    """High-level voice streaming session wrapper.

    Obtained from AndroidTVRemote.start_voice().
    """

    def __init__(self, proto: RemoteProtocol, session_id: int, *, sample_rate: int = VOICE_SAMPLE_RATE) -> None:
        """Initialize.

        param proto: RemoteProtocol instance.
        param session_id: voice session id.
        param sample_rate: sample rate in Hz the session was started with.
        """
        self._proto = proto
        self.session_id = session_id
        self.sample_rate = sample_rate
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the voice session is over: ended with end(), ended by the device, or the connection is lost."""
        return self._closed or not self._proto.is_voice_session_open(self.session_id)

    def send_chunk(self, chunk: bytes) -> bool:
        """Send a chunk of audio data.

        - The audio data must be 16-bit PCM, mono, at the sample rate of the session (``sample_rate``).
        - The audio is sent unchanged in messages of the session's chunk size, 100 ms of audio by
          default. Audio that does not fill a message waits for the next chunk, or for end(), which
          sends the rest in whole samples.

        :param chunk: The PCM audio data chunk to be sent, of any length.
        :return: False if the voice session is closed: ended with end() or by the device, for example
            when it stopped listening. The audio is not sent then.
        :raises ConnectionClosed: If the connection is lost.
        """
        if self._closed:
            LOGGER.debug("VoiceStream already closed")
            return False
        if not self._proto.send_voice_chunk(chunk, self.session_id):
            self._closed = True
            return False
        return True

    def end(self) -> None:
        """End the voice stream."""
        if not self._closed:
            self._proto.end_voice(self.session_id)
            self._closed = True

    async def __aenter__(self) -> VoiceStream:
        """Enter async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """End the asynchronous context manager session.

        This method implements the asynchronous exit for a context manager. It is called
        when execution leaves the `async with` block that the instance of the class
        is managing.

        :param exc_type: The exception type raised within the context block if an exception occurred.
        :param exc: The exception object raised within the context block if an exception was raised.
        :param tb: The traceback object associated with the raised exception, if any.
        """
        self.end()
