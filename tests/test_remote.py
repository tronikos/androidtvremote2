"""Tests for RemoteProtocol, the remote protocol with an Android TV."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest

from androidtvremote2.exceptions import ConnectionClosed, PushToTalkNotEnabled, VoiceSessionInProgress
from androidtvremote2.remote import (
    VOICE_CHUNK_MAX_SIZE,
    VOICE_CHUNK_MS,
    VOICE_PUSH_TO_TALK_SAMPLE_RATES,
    VOICE_SAMPLE_RATE,
    VOICE_SAMPLE_RATES,
    Feature,
)
from androidtvremote2.remotemessage_pb2 import RemoteDirection, RemoteKeyCode, RemoteMessage, RemoteVoiceEnd

if TYPE_CHECKING:
    from collections.abc import Callable

    from .conftest import RemoteHarness

ALL_FEATURES = Feature.PING | Feature.KEY | Feature.IME | Feature.VOICE | Feature.POWER | Feature.VOLUME | Feature.APP_LINK

# Bytes of audio in one message of a session at the default 8 kHz: 100 ms.
CHUNK = VOICE_SAMPLE_RATE * 2 * VOICE_CHUNK_MS // 1000


def configure_msg(code1: int = int(ALL_FEATURES)) -> RemoteMessage:
    """Build the remote_configure message the device sends first."""
    msg = RemoteMessage()
    msg.remote_configure.code1 = code1
    msg.remote_configure.device_info.vendor = "NVIDIA"
    msg.remote_configure.device_info.model = "SHIELD Android TV"
    msg.remote_configure.device_info.app_version = "1.2.3"
    return msg


# --- handshake and message handling -------------------------------------------------


async def test_configure_reports_device_info_and_negotiates_features(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """remote_configure populates device_info and is answered with our own configure."""
    harness = remote_factory()
    harness.receive(configure_msg())

    assert harness.protocol.device_info == {
        "manufacturer": "NVIDIA",
        "model": "SHIELD Android TV",
        "sw_version": "1.2.3",
    }
    (reply,) = harness.sent()
    assert reply.remote_configure.code1 == int(ALL_FEATURES)
    assert reply.remote_configure.device_info.package_name == "atvremote"
    assert reply.remote_configure.device_info.app_version == "1.0.0"


async def test_features_are_intersected_with_the_device(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Features the device doesn't advertise are dropped from the active set."""
    harness = remote_factory(enable_voice=True)
    assert harness.protocol.is_voice_enabled is True

    harness.receive(configure_msg(int(ALL_FEATURES & ~Feature.VOICE)))

    assert harness.protocol.is_voice_enabled is False
    (reply,) = harness.sent()
    assert not reply.remote_configure.code1 & Feature.VOICE


async def test_ime_can_be_disabled_by_the_client(remote_factory: Callable[..., RemoteHarness]) -> None:
    """enable_ime=False keeps the IME bit out of the requested features."""
    harness = remote_factory(enable_ime=False)
    harness.receive(configure_msg())
    (reply,) = harness.sent()
    assert not reply.remote_configure.code1 & Feature.IME


@pytest.mark.parametrize("missing", [Feature.KEY, Feature.APP_LINK])
async def test_missing_essential_feature_is_logged_as_an_error(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture, missing: Feature
) -> None:
    """A device that can't accept keys or app links gets a actionable error message."""
    harness = remote_factory()
    with caplog.at_level(logging.ERROR, logger="androidtvremote2"):
        harness.receive(configure_msg(int(ALL_FEATURES & ~missing)))
    assert "Try clearing the storage" in caplog.text


async def test_unknown_feature_bits_do_not_break_negotiation(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """Feature bits this library doesn't know about are simply not requested."""
    harness = remote_factory()
    harness.receive(configure_msg(int(ALL_FEATURES) | 1 << 20))
    (reply,) = harness.sent()
    assert reply.remote_configure.code1 == int(ALL_FEATURES)


async def test_set_active_is_answered(remote_factory: Callable[..., RemoteHarness]) -> None:
    """remote_set_active is answered with the active feature set."""
    harness = remote_factory()
    harness.receive(configure_msg())
    harness.clear()

    msg = RemoteMessage()
    msg.remote_set_active.active = 622
    harness.receive(msg)

    (reply,) = harness.sent()
    assert reply.remote_set_active.active == int(ALL_FEATURES)


async def test_ping_is_answered_with_the_same_value(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Ping requests are echoed back so the device keeps the connection."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_ping_request.val1 = 4242
    harness.receive(msg)

    (reply,) = harness.sent()
    assert reply.remote_ping_response.val1 == 4242


async def test_remote_start_updates_is_on_and_resolves_the_future(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """remote_start marks the remote as started and reports the power state."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_start.started = True
    harness.receive(msg)

    assert harness.protocol.is_on is True
    assert harness.is_on_updates == [True]
    assert harness.protocol._on_remote_started.result() is True

    msg = RemoteMessage()
    msg.remote_start.started = False
    harness.receive(msg)
    assert harness.protocol.is_on is False
    assert harness.is_on_updates == [True, False]
    # Nothing is sent in response to remote_start.
    assert harness.sent() == []


async def test_ime_key_inject_updates_current_app(remote_factory: Callable[..., RemoteHarness]) -> None:
    """The foreground app is taken from remote_ime_key_inject."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_ime_key_inject.app_info.app_package = "com.google.android.youtube.tv"
    harness.receive(msg)

    assert harness.protocol.current_app == "com.google.android.youtube.tv"
    assert harness.current_app_updates == ["com.google.android.youtube.tv"]


async def test_volume_level_updates_volume_info(remote_factory: Callable[..., RemoteHarness]) -> None:
    """remote_set_volume_level is exposed as volume_info and reported to callbacks."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_set_volume_level.volume_level = 12
    msg.remote_set_volume_level.volume_max = 100
    msg.remote_set_volume_level.volume_muted = True
    harness.receive(msg)

    assert harness.protocol.volume_info == {"level": 12, "max": 100, "muted": True}
    assert harness.volume_info_updates == [{"level": 12, "max": 100, "muted": True}]


async def test_send_text_uses_the_focused_fields_counters(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """ime_counter and ime_field_counter come from remote_ime_key_inject, not overwritten by batch_edit."""
    harness = remote_factory()
    inject = RemoteMessage()
    inject.remote_ime_key_inject.app_info.app_package = "org.jellyfin.androidtv"
    inject.remote_ime_key_inject.app_info.counter = 5
    inject.remote_ime_key_inject.text_field_status.counter_field = 141
    harness.receive(inject)
    batch = RemoteMessage()
    batch.remote_ime_batch_edit.ime_counter = 1
    batch.remote_ime_batch_edit.field_counter = 1
    harness.receive(batch)

    assert (harness.protocol.ime_counter, harness.protocol.ime_field_counter) == (5, 141)

    harness.protocol.send_text("hi")
    (sent,) = harness.sent()
    assert sent.remote_ime_batch_edit.ime_counter == 5
    assert sent.remote_ime_batch_edit.field_counter == 141


async def test_ime_show_request_updates_the_field_counter(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """A focused field announces updated counter_field in remote_ime_show_request."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_ime_show_request.remote_text_field_status.counter_field = 7
    harness.receive(msg)

    assert harness.protocol.ime_field_counter == 7


async def test_ime_batch_edit_is_used_when_key_inject_has_no_counters(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """When key_inject carries zero counters, batch_edit counters are used and stale counters are cleared."""
    harness = remote_factory()
    inject = RemoteMessage()
    inject.remote_ime_key_inject.app_info.app_package = "com.android.vending"
    inject.remote_ime_key_inject.app_info.counter = 3
    inject.remote_ime_key_inject.text_field_status.counter_field = 38
    harness.receive(inject)
    assert (harness.protocol.ime_counter, harness.protocol.ime_field_counter) == (3, 38)

    # Switching to an app that reports 0 counters clears the previous app's counters.
    youtube = RemoteMessage()
    youtube.remote_ime_key_inject.app_info.app_package = "com.google.android.youtube.tv"
    harness.receive(youtube)
    assert (harness.protocol.ime_counter, harness.protocol.ime_field_counter) == (0, 0)

    # A subsequent batch_edit populates the counters as fallback.
    batch = RemoteMessage()
    batch.remote_ime_batch_edit.ime_counter = 9
    batch.remote_ime_batch_edit.field_counter = 4
    harness.receive(batch)
    assert (harness.protocol.ime_counter, harness.protocol.ime_field_counter) == (9, 4)


async def test_remote_error_is_logged_as_an_error(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """An error reported by the device is surfaced, not swallowed as 'unhandled'."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_error.code = 6
    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(msg)

    assert "Received an error from the device" in caplog.text
    assert "Unhandled" not in caplog.text
    assert harness.sent() == []


async def test_unhandled_message_is_logged_and_ignored(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """A message this library has no branch for doesn't produce a reply."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_app_link_launch_request.app_link = "https://example.com"
    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(msg)

    assert "Unhandled" in caplog.text
    assert harness.sent() == []


async def test_undecodable_message_does_not_raise(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """Garbage that happens to be framed correctly is logged and skipped."""
    harness = remote_factory()
    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.protocol.data_received(b"\x03\xff\xff\xff")

    assert "Couldn't parse as RemoteMessage" in caplog.text


# --- sending commands ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("key_code", "expected"),
    [
        (26, 26),
        ("POWER", RemoteKeyCode.KEYCODE_POWER),
        ("KEYCODE_POWER", RemoteKeyCode.KEYCODE_POWER),
        ("power", RemoteKeyCode.KEYCODE_POWER),
        ("keycode_power", RemoteKeyCode.KEYCODE_POWER),
        ("DPAD_UP", RemoteKeyCode.KEYCODE_DPAD_UP),
    ],
)
async def test_send_key_command_accepts_ints_and_names(
    remote_factory: Callable[..., RemoteHarness], key_code: int | str, expected: int
) -> None:
    """Key codes can be ints, bare names or fully qualified names, in any case."""
    harness = remote_factory()
    harness.protocol.send_key_command(key_code)

    (sent,) = harness.sent()
    assert sent.remote_key_inject.key_code == expected
    assert sent.remote_key_inject.direction == RemoteDirection.SHORT


@pytest.mark.parametrize("direction", ["START_LONG", "start_long", RemoteDirection.START_LONG])
async def test_send_key_command_accepts_directions(remote_factory: Callable[..., RemoteHarness], direction: int | str) -> None:
    """Directions can be given as ints or as case insensitive names."""
    harness = remote_factory()
    harness.protocol.send_key_command("POWER", direction)

    (sent,) = harness.sent()
    assert sent.remote_key_inject.direction == RemoteDirection.START_LONG


@pytest.mark.parametrize(("key_code", "direction"), [("NOT_A_KEY", "SHORT"), ("POWER", "SIDEWAYS")])
async def test_send_key_command_rejects_unknown_names(
    remote_factory: Callable[..., RemoteHarness], key_code: str, direction: str
) -> None:
    """Unknown key codes and directions raise ValueError."""
    harness = remote_factory()
    with pytest.raises(ValueError, match="Enum"):
        harness.protocol.send_key_command(key_code, direction)


@pytest.mark.parametrize("prefix", ["text:", "TEXT:", "Text:"])
async def test_send_key_command_dispatches_the_text_prefix(remote_factory: Callable[..., RemoteHarness], prefix: str) -> None:
    """A 'text:' prefixed key code is sent through the input method instead."""
    harness = remote_factory()
    harness.protocol.send_key_command(prefix + "Hello World!")

    (sent,) = harness.sent()
    assert sent.HasField("remote_ime_batch_edit")
    assert sent.remote_ime_batch_edit.edit_info[0].text_field_status.value == "Hello World!"


async def test_send_text_builds_the_batch_edit(remote_factory: Callable[..., RemoteHarness]) -> None:
    """send_text puts the cursor after the text: start and end are its length."""
    harness = remote_factory()
    harness.protocol.send_text("abcd")

    (sent,) = harness.sent()
    edit = sent.remote_ime_batch_edit.edit_info[0]
    assert edit.insert == 1
    assert edit.text_field_status.value == "abcd"
    assert edit.text_field_status.start == 4
    assert edit.text_field_status.end == 4


async def test_send_text_rejects_empty_text(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Empty text is rejected rather than sent as a malformed edit."""
    harness = remote_factory()
    with pytest.raises(ValueError, match="Text cannot be empty"):
        harness.protocol.send_text("")
    assert harness.sent() == []


async def test_send_launch_app_command(remote_factory: Callable[..., RemoteHarness]) -> None:
    """App links are forwarded verbatim by the protocol layer."""
    harness = remote_factory()
    harness.protocol.send_launch_app_command("https://www.youtube.com")

    (sent,) = harness.sent()
    assert sent.remote_app_link_launch_request.app_link == "https://www.youtube.com"


async def yield_to_loop(times: int = 3) -> None:
    """Let pending callbacks run without advancing the clock meaningfully."""
    for _ in range(times):
        await asyncio.sleep(0)


# --- voice --------------------------------------------------------------------------


async def begin_voice(
    harness: RemoteHarness, session_id: int = 77, timeout: float = 1.0, sample_rate: int = VOICE_SAMPLE_RATE
) -> int:
    """Start a voice session, answering remote_voice_begin as the device would."""
    task = asyncio.ensure_future(harness.protocol.start_voice(timeout, sample_rate=sample_rate))
    await yield_to_loop()
    msg = RemoteMessage()
    msg.remote_voice_begin.session_id = session_id
    harness.receive(msg)
    return await task


async def test_start_voice_sends_search_then_voice_begin(remote_factory: Callable[..., RemoteHarness]) -> None:
    """start_voice sends KEYCODE_SEARCH and echoes remote_voice_begin back."""
    harness = remote_factory()
    session_id = await begin_voice(harness)

    assert session_id == 77
    sent = harness.sent()
    assert sent[0].remote_key_inject.key_code == RemoteKeyCode.KEYCODE_SEARCH
    begin = sent[-1].remote_voice_begin
    assert begin.session_id == 77
    # The audio configuration: 8000 Hz, CHANNEL_IN_MONO, ENCODING_PCM_16BIT.
    assert (begin.sample_rate, begin.channel_config, begin.audio_format) == (8000, 16, 2)


@pytest.mark.parametrize("sample_rate", VOICE_SAMPLE_RATES)
async def test_start_voice_sends_the_sample_rate(remote_factory: Callable[..., RemoteHarness], sample_rate: int) -> None:
    """The voice begin sent to the device carries the sample rate of the audio."""
    harness = remote_factory()
    await begin_voice(harness, sample_rate=sample_rate)

    assert harness.sent()[-1].remote_voice_begin.sample_rate == sample_rate


@pytest.mark.parametrize("sample_rate", [0, 11025, 22050, 32000, 44100, 96000])
async def test_start_voice_rejects_an_unsupported_sample_rate(
    remote_factory: Callable[..., RemoteHarness], sample_rate: int
) -> None:
    """A sample rate the device does not take raises ValueError before anything is sent."""
    harness = remote_factory()
    with pytest.raises(ValueError, match="Unsupported voice sample rate"):
        await harness.protocol.start_voice(sample_rate=sample_rate)

    assert harness.sent() == []
    assert await begin_voice(harness) == 77


async def test_start_voice_times_out_without_a_response(remote_factory: Callable[..., RemoteHarness]) -> None:
    """A device that never begins voice produces a TimeoutError."""
    harness = remote_factory()
    with pytest.raises(asyncio.TimeoutError):
        await harness.protocol.start_voice(timeout=0.01)

    # The failed attempt must not leave a session behind.
    assert harness.protocol._voice_session_id is None
    session_id = await begin_voice(harness)
    assert session_id == 77


async def test_start_voice_requires_a_connection(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Starting a session on a closed connection raises ConnectionClosed."""
    harness = remote_factory()
    harness.transport.close()
    with pytest.raises(ConnectionClosed):
        await harness.protocol.start_voice()


async def test_start_voice_rejects_a_second_session(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Only one voice session can be open at a time, until it is ended.

    Regression test: the guard used to only cover the setup of the session, so a
    second sequential start_voice() silently opened a second session.
    """
    harness = remote_factory()
    await begin_voice(harness)

    with pytest.raises(VoiceSessionInProgress):
        await harness.protocol.start_voice()

    harness.protocol.end_voice(77)
    assert await begin_voice(harness, session_id=78) == 78


async def test_start_voice_rejects_a_concurrent_session(remote_factory: Callable[..., RemoteHarness]) -> None:
    """A second start_voice while the first is still awaiting is rejected too."""
    harness = remote_factory()
    task = asyncio.ensure_future(harness.protocol.start_voice(timeout=1.0))
    await yield_to_loop()

    with pytest.raises(VoiceSessionInProgress):
        await harness.protocol.start_voice()

    msg = RemoteMessage()
    msg.remote_voice_begin.session_id = 5
    harness.receive(msg)
    assert await task == 5


async def test_losing_the_connection_clears_the_voice_session(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """A dropped connection doesn't leave a session id blocking future sessions."""
    harness = remote_factory()
    await begin_voice(harness)
    harness.protocol.connection_lost(None)

    assert harness.protocol._voice_session_id is None


def voice_end_from_device(session_id: int) -> RemoteMessage:
    """Build the message a device sends when it ends a voice session."""
    msg = RemoteMessage()
    msg.remote_voice_payload = RemoteVoiceEnd(session_id=session_id).SerializeToString()
    return msg


async def test_device_ending_the_voice_session_clears_it(remote_factory: Callable[..., RemoteHarness]) -> None:
    """The device stops listening: field 31 with a RemoteVoiceEnd closes the open session."""
    harness = remote_factory()
    await begin_voice(harness)
    harness.clear()

    harness.protocol.send_voice_chunk(b"a" * (CHUNK // 2), 77)
    harness.receive(voice_end_from_device(77))

    assert harness.protocol._voice_session_id is None
    # Audio and the end for the ended session are not sent, nor the audio that was waiting.
    assert harness.protocol.send_voice_chunk(b"a" * CHUNK, 77) is False
    harness.protocol.end_voice(77)
    assert harness.sent() == []
    assert await begin_voice(harness, session_id=78) == 78
    harness.clear()
    harness.protocol.send_voice_chunk(b"b" * 4, 78)
    harness.protocol.end_voice(78)
    assert voice_payloads(harness) == [b"b" * 4]


async def test_device_ending_another_voice_session_is_ignored(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """An end for a session id that is not the open one leaves the open session alone."""
    harness = remote_factory()
    await begin_voice(harness)

    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(voice_end_from_device(5))

    assert harness.protocol._voice_session_id == 77
    assert "not the open session" in caplog.text


# --- push-to-talk -------------------------------------------------------------------


def push_to_talk_harness(remote_factory: Callable[..., RemoteHarness]) -> RemoteHarness:
    """Return a harness with push-to-talk requested and offered by the device, its messages cleared."""
    harness = remote_factory(enable_voice=False, enable_push_to_talk=True)
    harness.receive(configure_msg(int(ALL_FEATURES | Feature.PTT_ASSISTANT)))
    harness.clear()
    return harness


async def test_push_to_talk_is_requested_with_voice(remote_factory: Callable[..., RemoteHarness]) -> None:
    """enable_push_to_talk requests PTT_ASSISTANT, and voice with it."""
    harness = remote_factory(enable_voice=False, enable_push_to_talk=True)
    harness.receive(configure_msg(int(ALL_FEATURES | Feature.PTT_ASSISTANT)))

    (reply,) = harness.sent()
    assert reply.remote_configure.code1 & Feature.PTT_ASSISTANT
    assert reply.remote_configure.code1 & Feature.VOICE
    assert harness.protocol.is_push_to_talk_enabled is True
    assert harness.protocol.is_voice_enabled is True


async def test_push_to_talk_is_not_requested_by_default(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Without enable_push_to_talk the feature is not requested, even if the device offers it."""
    harness = remote_factory()
    harness.receive(configure_msg(int(ALL_FEATURES | Feature.PTT_ASSISTANT)))

    (reply,) = harness.sent()
    assert not reply.remote_configure.code1 & Feature.PTT_ASSISTANT
    assert harness.protocol.is_push_to_talk_enabled is False


async def test_push_to_talk_needs_the_device(remote_factory: Callable[..., RemoteHarness]) -> None:
    """A device that does not offer PTT_ASSISTANT leaves push-to-talk off; nothing is sent for it."""
    harness = remote_factory(enable_push_to_talk=True)
    harness.receive(configure_msg())
    harness.clear()

    assert harness.protocol.is_push_to_talk_enabled is False
    with pytest.raises(PushToTalkNotEnabled):
        await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    assert harness.sent() == []


async def test_push_to_talk_begins_a_session_without_a_key(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Push-to-talk sends only remote_voice_begin, with a negative id and the audio configuration."""
    harness = push_to_talk_harness(remote_factory)

    session_id = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)

    assert session_id == -1
    (sent,) = harness.sent()
    begin = sent.remote_voice_begin
    assert (begin.session_id, begin.sample_rate, begin.channel_config, begin.audio_format) == (-1, 16000, 16, 2)
    assert harness.protocol.send_voice_chunk(b"\x01\x02", -1) is True


async def test_push_to_talk_sessions_count_down(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Each push-to-talk session gets the next negative id."""
    harness = push_to_talk_harness(remote_factory)

    first = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.protocol.end_voice(first)
    second = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)

    assert (first, second) == (-1, -2)
    assert harness.sent()[-1].remote_voice_begin.session_id == -2


@pytest.mark.parametrize("sample_rate", VOICE_PUSH_TO_TALK_SAMPLE_RATES)
async def test_push_to_talk_sends_the_sample_rate(remote_factory: Callable[..., RemoteHarness], sample_rate: int) -> None:
    """Push-to-talk takes 8000 and 16000 Hz."""
    harness = push_to_talk_harness(remote_factory)
    await harness.protocol.start_voice(sample_rate=sample_rate, push_to_talk=True)

    assert harness.sent()[-1].remote_voice_begin.sample_rate == sample_rate


@pytest.mark.parametrize("sample_rate", [12000, 24000, 48000, 11025])
async def test_push_to_talk_rejects_other_sample_rates(remote_factory: Callable[..., RemoteHarness], sample_rate: int) -> None:
    """16000 must be a multiple of the push-to-talk sample rate; nothing is sent otherwise."""
    harness = push_to_talk_harness(remote_factory)
    with pytest.raises(ValueError, match="Unsupported voice sample rate"):
        await harness.protocol.start_voice(sample_rate=sample_rate, push_to_talk=True)

    assert harness.sent() == []


async def test_push_to_talk_rejects_a_second_session(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Only one voice session is open at a time, also with push-to-talk."""
    harness = push_to_talk_harness(remote_factory)
    await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.clear()

    with pytest.raises(VoiceSessionInProgress):
        await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    assert harness.sent() == []


async def test_device_ending_a_push_to_talk_session_clears_it(remote_factory: Callable[..., RemoteHarness]) -> None:
    """The device ends a push-to-talk session as any other, with its negative id."""
    harness = push_to_talk_harness(remote_factory)
    session_id = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.clear()

    harness.receive(voice_end_from_device(session_id))

    assert harness.protocol.send_voice_chunk(b"\x01\x02", session_id) is False
    assert harness.sent() == []


def error_from_device(code: int, begin_session_id: int | None = None) -> RemoteMessage:
    """Build the remote_error the device sends, with the remote_voice_begin it is about if given."""
    msg = RemoteMessage()
    msg.remote_error.code = code
    if begin_session_id is not None:
        msg.remote_error.message.remote_voice_begin.session_id = begin_session_id
    return msg


async def test_rejected_push_to_talk_closes_the_session(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """Error 8 ends the open push-to-talk session: audio is no longer sent, and a new session can start."""
    harness = push_to_talk_harness(remote_factory)
    session_id = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.clear()

    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(error_from_device(8))

    assert "could not start push-to-talk session -1" in caplog.text
    assert harness.protocol.send_voice_chunk(b"\x01\x02", session_id) is False
    assert harness.sent() == []
    assert await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True) == -2


async def test_rejected_push_to_talk_of_the_open_session_closes_it(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Error 8 that names the open push-to-talk session ends it."""
    harness = push_to_talk_harness(remote_factory)
    session_id = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)

    harness.receive(error_from_device(8, begin_session_id=session_id))

    assert harness.protocol.is_voice_session_open(session_id) is False


async def test_late_rejection_of_an_earlier_push_to_talk_session_is_ignored(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """Error 8 that names an earlier push-to-talk session leaves the open one, a newer one, alone."""
    harness = push_to_talk_harness(remote_factory)
    first = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.protocol.end_voice(first)
    second = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    harness.clear()

    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(error_from_device(8, begin_session_id=first))

    assert "Ignoring the rejection of push-to-talk session -1: session -2 is open" in caplog.text
    assert harness.protocol.is_voice_session_open(second) is True
    assert harness.protocol.send_voice_chunk(b"\x01\x02", second) is True


async def test_error_8_without_push_to_talk_is_logged_as_an_error(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """Error 8 leaves a session begun with the search key open and is logged as any error."""
    harness = remote_factory()
    session_id = await begin_voice(harness)

    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(error_from_device(8))

    assert "Received an error from the device: code: 8" in caplog.text
    assert harness.protocol.send_voice_chunk(b"\x01\x02", session_id) is True


async def test_voice_begin_with_several_packages(remote_factory: Callable[..., RemoteHarness]) -> None:
    """The device can name several packages of the recording app in remote_voice_begin."""
    harness = remote_factory()
    task = asyncio.ensure_future(harness.protocol.start_voice(1.0))
    await yield_to_loop()
    msg = RemoteMessage()
    msg.remote_voice_begin.session_id = 9
    msg.remote_voice_begin.package_name.extend(["com.example.search", "com.example.shared"])
    received = RemoteMessage.FromString(msg.SerializeToString())
    assert list(received.remote_voice_begin.package_name) == ["com.example.search", "com.example.shared"]
    harness.receive(received)

    assert await task == 9
    assert harness.sent()[-1].remote_voice_begin.session_id == 9


async def test_audio_for_a_session_that_is_not_open_is_not_sent(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """send_voice_chunk returns False and sends nothing without an open session, or for another one."""
    harness = remote_factory()
    assert harness.protocol.send_voice_chunk(b"a" * CHUNK, 77) is False

    await begin_voice(harness)
    harness.clear()
    assert harness.protocol.send_voice_chunk(b"a" * CHUNK, 5) is False
    assert harness.sent() == []


async def test_ending_a_session_that_is_not_open_sends_nothing(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """end_voice for a session that is not open does nothing, and leaves the open one alone."""
    harness = remote_factory()
    harness.protocol.end_voice(77)
    assert harness.sent() == []

    await begin_voice(harness)
    harness.clear()
    harness.protocol.end_voice(5)
    assert harness.sent() == []
    assert harness.protocol._voice_session_id == 77


async def test_end_voice_sends_the_end_message(remote_factory: Callable[..., RemoteHarness]) -> None:
    """end_voice tells the device the session is over."""
    harness = remote_factory()
    await begin_voice(harness)
    harness.clear()

    harness.protocol.end_voice(77)
    (sent,) = harness.sent()
    assert sent.remote_voice_end.session_id == 77


def voice_payloads(harness: RemoteHarness) -> list[bytes]:
    """Return the raw audio of every remote_voice_payload sent so far."""
    return [msg.remote_voice_payload for msg in harness.sent() if msg.HasField("remote_voice_payload")]


@pytest.mark.parametrize(
    ("size", "sent", "at_end"),
    [
        (0, [], []),
        (2, [], [2]),
        (CHUNK, [CHUNK], []),
        (CHUNK + 2, [CHUNK], [2]),
        (3 * CHUNK + 100, [CHUNK] * 3, [100]),
    ],
)
async def test_voice_audio_is_sent_in_chunks_and_the_rest_at_the_end(
    remote_factory: Callable[..., RemoteHarness], size: int, sent: list[int], at_end: list[int]
) -> None:
    """Audio goes out in payloads of CHUNK; the rest waits for end_voice, unchanged and unpadded."""
    harness = remote_factory()
    await begin_voice(harness)
    harness.clear()
    audio = bytes(i % 256 for i in range(size))
    harness.protocol.send_voice_chunk(audio, 77)
    assert [len(p) for p in voice_payloads(harness)] == sent

    harness.protocol.end_voice(77)
    payloads = voice_payloads(harness)
    assert [len(p) for p in payloads] == sent + at_end
    assert b"".join(payloads) == audio
    assert harness.sent()[-1].remote_voice_end.session_id == 77


@pytest.mark.parametrize(("sample_rate", "size"), [(8000, 1600), (16000, 3200), (48000, 9600)])
async def test_voice_messages_hold_100_ms_by_default(
    remote_factory: Callable[..., RemoteHarness], sample_rate: int, size: int
) -> None:
    """Without a chunk size, a message holds 100 ms of audio at the session's sample rate."""
    harness = remote_factory()
    await begin_voice(harness, sample_rate=sample_rate)
    harness.clear()

    harness.protocol.send_voice_chunk(b"a" * (2 * size + 2), 77)

    assert voice_payloads(harness) == [b"a" * size] * 2


async def test_voice_messages_take_the_given_chunk_size(remote_factory: Callable[..., RemoteHarness]) -> None:
    """A chunk size given at the start sets the size of every message of the session."""
    harness = remote_factory()
    task = asyncio.ensure_future(harness.protocol.start_voice(1.0, sample_rate=16000, chunk_size=200))
    await yield_to_loop()
    begin = RemoteMessage()
    begin.remote_voice_begin.session_id = 77
    harness.receive(begin)
    await task
    harness.clear()

    harness.protocol.send_voice_chunk(b"a" * 450, 77)
    harness.protocol.end_voice(77)

    assert voice_payloads(harness) == [b"a" * 200, b"a" * 200, b"a" * 50]


@pytest.mark.parametrize("chunk_size", [0, -2, 201, VOICE_CHUNK_MAX_SIZE + 2])
async def test_start_voice_rejects_an_invalid_chunk_size(
    remote_factory: Callable[..., RemoteHarness], chunk_size: int
) -> None:
    """A chunk size that is not a positive even number up to 20 KiB raises ValueError before anything is sent."""
    harness = push_to_talk_harness(remote_factory)
    with pytest.raises(ValueError, match="Unsupported voice chunk size"):
        await harness.protocol.start_voice(sample_rate=16000, chunk_size=chunk_size)
    with pytest.raises(ValueError, match="Unsupported voice chunk size"):
        await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True, chunk_size=chunk_size)

    assert harness.sent() == []


async def test_voice_messages_take_the_largest_chunk_size(remote_factory: Callable[..., RemoteHarness]) -> None:
    """20 KiB is the largest chunk size: messages of that size are sent."""
    harness = remote_factory()
    task = asyncio.ensure_future(harness.protocol.start_voice(1.0, chunk_size=VOICE_CHUNK_MAX_SIZE))
    await yield_to_loop()
    begin = RemoteMessage()
    begin.remote_voice_begin.session_id = 77
    harness.receive(begin)
    await task
    harness.clear()

    harness.protocol.send_voice_chunk(b"a" * (VOICE_CHUNK_MAX_SIZE + 2), 77)

    assert voice_payloads(harness) == [b"a" * VOICE_CHUNK_MAX_SIZE]


async def test_voice_payloads_stay_in_whole_samples(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Odd chunks from the caller never make an odd payload, which the device would cut short."""
    harness = remote_factory()
    await begin_voice(harness)
    harness.clear()
    audio = bytes(i % 256 for i in range(2 * CHUNK + 3))
    for piece in (audio[:1], audio[1 : CHUNK + 1], audio[CHUNK + 1 :]):
        harness.protocol.send_voice_chunk(piece, 77)
    harness.protocol.end_voice(77)

    payloads = voice_payloads(harness)
    assert all(len(p) % 2 == 0 for p in payloads)
    # Only the odd last byte, half a sample, is left out.
    assert b"".join(payloads) == audio[:-1]


async def test_voice_payload_is_raw_audio(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Field 31 carries the audio bytes themselves, not a message wrapping them with the session id.

    A wrapper's header would reach the device's audio stream as part of the samples.
    """
    harness = remote_factory()
    await begin_voice(harness)
    harness.clear()
    audio = b"\x01\x02" * (CHUNK // 2)
    assert harness.protocol.send_voice_chunk(audio, 77) is True

    (sent,) = harness.sent()
    # Tag of field 31 with wire type 2 (0xfa 0x01), the length 1600 (0xc0 0x0c), then the audio.
    assert sent.SerializeToString() == b"\xfa\x01\xc0\x0c" + audio


async def test_send_voice_chunk_requires_a_connection(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Audio sent after the connection dropped raises instead of vanishing."""
    harness = remote_factory()
    harness.transport.close()
    with pytest.raises(ConnectionClosed):
        harness.protocol.send_voice_chunk(b"a" * CHUNK, 77)


async def test_unexpected_voice_begin_is_ignored(
    remote_factory: Callable[..., RemoteHarness], caplog: pytest.LogCaptureFixture
) -> None:
    """A remote_voice_begin nobody asked for doesn't raise."""
    harness = remote_factory()
    msg = RemoteMessage()
    msg.remote_voice_begin.session_id = 3
    with caplog.at_level(logging.DEBUG, logger="androidtvremote2"):
        harness.receive(msg)

    assert "no client request available" in caplog.text


# --- idle disconnect ----------------------------------------------------------------


async def test_idle_disconnect_task_is_replaced_on_activity(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """Each message resets the idle timer, cancelling the previous task."""
    harness = remote_factory()
    first = harness.protocol._idle_disconnect_task
    assert first is not None

    harness.protocol.send_key_command("POWER")
    second = harness.protocol._idle_disconnect_task
    await yield_to_loop()

    assert second is not None
    assert second is not first
    assert first.cancelled()
    assert not second.done()


async def test_voice_messages_reset_the_idle_timer(remote_factory: Callable[..., RemoteHarness]) -> None:
    """Beginning, streaming and ending a voice session reset the idle timer, as other commands do.

    A push-to-talk session exchanges no key and no answer of the device; a long session must not
    end the connection as idle.
    """
    harness = push_to_talk_harness(remote_factory)
    tasks = [harness.protocol._idle_disconnect_task]

    session_id = await harness.protocol.start_voice(sample_rate=16000, push_to_talk=True)
    tasks.append(harness.protocol._idle_disconnect_task)
    harness.protocol.send_voice_chunk(b"a" * 3200, session_id)
    tasks.append(harness.protocol._idle_disconnect_task)
    harness.protocol.end_voice(session_id)
    tasks.append(harness.protocol._idle_disconnect_task)
    await yield_to_loop()

    assert all(task is not None for task in tasks)
    assert len({id(task) for task in tasks}) == len(tasks)
    assert all(task.cancelled() for task in tasks[:-1] if task is not None)
    assert tasks[-1] is not None
    assert not tasks[-1].done()


async def test_connection_lost_cancels_the_idle_disconnect_task(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """A lost connection doesn't leave a task pending for another 16 seconds.

    Regression test: the task used to outlive the connection, keeping the protocol
    alive and logging 'Task was destroyed but it is pending' at shutdown.
    """
    harness = remote_factory()
    task = harness.protocol._idle_disconnect_task
    assert task is not None

    harness.protocol.connection_lost(None)
    await yield_to_loop()

    assert harness.protocol._idle_disconnect_task is None
    assert task.cancelled()


async def test_close_cancels_the_idle_disconnect_task(remote_factory: Callable[..., RemoteHarness]) -> None:
    """close() stops the timer even if connection_lost hasn't run yet."""
    harness = remote_factory()
    task = harness.protocol._idle_disconnect_task
    assert task is not None

    harness.protocol.close()
    await yield_to_loop()

    assert harness.protocol._idle_disconnect_task is None
    assert task.cancelled()
    assert harness.transport.is_closing()


async def test_no_new_idle_task_once_the_transport_is_closing(
    remote_factory: Callable[..., RemoteHarness],
) -> None:
    """Sending after close doesn't resurrect the idle disconnect task."""
    harness = remote_factory()
    harness.protocol.close()

    harness.protocol.send_key_command("POWER")

    assert harness.protocol._idle_disconnect_task is None


async def test_idle_disconnect_closes_the_connection(
    remote_factory: Callable[..., RemoteHarness], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the idle timeout the connection is closed and reported as lost."""
    harness = remote_factory()
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    # remote.py calls asyncio.sleep directly, so patching it here reaches that call.
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await harness.protocol._async_idle_disconnect()

    assert slept == [16]
    assert harness.transport.is_closing()
    assert isinstance(harness.protocol.on_con_lost.result(), Exception)
