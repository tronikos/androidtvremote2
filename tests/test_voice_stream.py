"""Tests for VoiceStream, the high level voice session wrapper."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest

from androidtvremote2 import VoiceStream
from androidtvremote2.exceptions import ConnectionClosed
from androidtvremote2.remote import VOICE_CHUNK_MS, VOICE_SAMPLE_RATE
from androidtvremote2.remotemessage_pb2 import RemoteMessage, RemoteVoiceEnd

if TYPE_CHECKING:
    from collections.abc import Callable

    from .conftest import RemoteHarness


# Bytes of audio in one message of a session at the default 8 kHz: 100 ms.
CHUNK = VOICE_SAMPLE_RATE * 2 * VOICE_CHUNK_MS // 1000


@pytest.fixture
async def stream(remote_factory: Callable[..., RemoteHarness]) -> tuple[VoiceStream, RemoteHarness]:
    """Return a VoiceStream on the open session 42 and the harness behind it."""
    harness = remote_factory()
    task = asyncio.ensure_future(harness.protocol.start_voice(1.0))
    for _ in range(3):
        await asyncio.sleep(0)
    msg = RemoteMessage()
    msg.remote_voice_begin.session_id = 42
    harness.receive(msg)
    assert await task == 42
    harness.clear()
    return VoiceStream(harness.protocol, 42), harness


async def test_sample_rate_defaults_to_8000(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """A stream created without a sample rate is one of 8000 Hz, the protocol's default."""
    voice, _harness = stream
    assert voice.sample_rate == VOICE_SAMPLE_RATE == 8000


async def test_send_chunk_forwards_to_the_protocol(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """Audio is forwarded to the protocol as it is."""
    voice, harness = stream
    assert voice.send_chunk(b"a" * CHUNK) is True

    (sent,) = harness.sent()
    assert sent.remote_voice_payload == b"a" * CHUNK


async def test_end_sends_voice_end_once(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """Ending twice only tells the device once."""
    voice, harness = stream
    voice.end()
    voice.end()

    assert voice.closed is True
    (sent,) = harness.sent()
    assert sent.remote_voice_end.session_id == 42


async def test_send_chunk_after_end_is_refused(
    stream: tuple[VoiceStream, RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """Audio sent after end() returns False instead of reaching the device."""
    voice, harness = stream
    voice.end()
    harness.clear()

    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        assert voice.send_chunk(b"a" * CHUNK) is False

    assert harness.sent() == []
    assert "VoiceStream already closed" in caplog.text


async def test_send_chunk_after_the_device_ended_the_session_is_refused(
    stream: tuple[VoiceStream, RemoteHarness],
) -> None:
    """When the device ended the session, audio is not sent, the stream is closed and end() sends nothing."""
    voice, harness = stream
    msg = RemoteMessage()
    msg.remote_voice_payload = RemoteVoiceEnd(session_id=42).SerializeToString()
    harness.receive(msg)

    assert voice.closed is True
    assert voice.send_chunk(b"a" * CHUNK) is False
    assert voice.closed is True
    voice.end()
    assert harness.sent() == []


async def test_closed_when_the_device_ended_the_session_without_a_chunk(
    stream: tuple[VoiceStream, RemoteHarness],
) -> None:
    """A caller that only waits for the device to end the session sees closed turn True."""
    voice, harness = stream
    assert voice.closed is False

    msg = RemoteMessage()
    msg.remote_voice_payload = RemoteVoiceEnd(session_id=42).SerializeToString()
    harness.receive(msg)

    assert voice.closed is True


async def test_closed_when_the_connection_is_lost(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """A lost connection closes the stream; a chunk sent then still raises ConnectionClosed."""
    voice, harness = stream
    harness.transport.close()
    harness.protocol.connection_lost(None)

    assert voice.closed is True
    with pytest.raises(ConnectionClosed):
        voice.send_chunk(b"a" * CHUNK)


async def test_send_chunk_raises_when_the_connection_is_gone(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """A lost connection surfaces as ConnectionClosed, not as silent data loss."""
    voice, harness = stream
    harness.transport.close()

    with pytest.raises(ConnectionClosed):
        voice.send_chunk(b"a" * CHUNK)


async def test_context_manager_ends_the_session(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """Leaving the async context manager ends the session."""
    voice, harness = stream
    async with voice as session:
        assert session is voice
        session.send_chunk(b"a" * CHUNK)

    assert harness.sent()[-1].remote_voice_end.session_id == 42


async def test_context_manager_ends_the_session_on_error(stream: tuple[VoiceStream, RemoteHarness]) -> None:
    """The session is ended even when the block raises."""
    voice, harness = stream
    with pytest.raises(RuntimeError, match="boom"):
        async with voice:
            raise RuntimeError("boom")

    assert harness.sent()[-1].remote_voice_end.session_id == 42
