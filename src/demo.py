# ruff: noqa: T201, PLR0912, PLR0915, ASYNC240, ASYNC250
"""Demo usage of AndroidTVRemote."""

import argparse
import asyncio
import logging
import os
import sys
import time
import wave
from typing import cast

import pyaudio
from pynput import keyboard
from zeroconf import ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from androidtvremote2 import (
    AndroidTVRemote,
    CannotConnect,
    ConnectionClosed,
    InvalidAuth,
    PushToTalkNotEnabled,
    VoiceSessionInProgress,
    VolumeInfo,
)
from androidtvremote2.remote import VOICE_PUSH_TO_TALK_SAMPLE_RATES, VOICE_SAMPLE_RATES

_LOGGER = logging.getLogger(__name__)

VOICE_ENABLED = True
VOICE_RECORD_SECONDS = 5
VOICE_STREAM_SECONDS = 10
VOICE_FORMAT = pyaudio.paInt16
VOICE_CHANNELS = 1
# Default sample rate in Hz for recording and streaming voice commands
VOICE_RATE = 16000
VOICE_FILE = "voice_command.wav"


async def _bind_keyboard(remote: AndroidTVRemote, voice_rate: int, *, push_to_talk: bool) -> None:
    voice_mode = " with push-to-talk" if push_to_talk else ""
    print(
        "\n\nYou can control the connected Android TV with:"
        "\n- arrow keys: move selected item"
        "\n- enter: run selected item"
        "\n- space: play/pause"
        "\n- home: go to the home screen"
        "\n- backspace or esc: go back"
        "\n- delete: power off/on"
        "\n- +/-: volume up/down"
        "\n- 'm': mute"
        "\n- 'y': YouTube"
        "\n- 'n': Netflix"
        "\n- 'd': Disney+"
        "\n- 'a': Amazon Prime Video"
        "\n- 'k': Kodi"
        "\n- 'q': quit"
        "\n- 't': send text 'Hello world' to Android TV"
        "\n- 'v': stream a voice command from the default audio input at " + str(voice_rate) + " Hz" + voice_mode + "."
        " Press v again to stop streaming."
        "\n- 'r': record a " + str(VOICE_RECORD_SECONDS) + "s voice command at " + str(voice_rate) + " Hz"
        "\n- 'p': play back pre-recorded voice command"
        "\n- 'w': send pre-recorded voice command in " + VOICE_FILE + " to Android TV" + voice_mode + "\n\n"
    )
    key_mappings = {
        keyboard.Key.up: "DPAD_UP",
        keyboard.Key.down: "DPAD_DOWN",
        keyboard.Key.left: "DPAD_LEFT",
        keyboard.Key.right: "DPAD_RIGHT",
        keyboard.Key.enter: "DPAD_CENTER",
        keyboard.Key.space: "MEDIA_PLAY_PAUSE",
        keyboard.Key.home: "HOME",
        keyboard.Key.backspace: "BACK",
        keyboard.Key.esc: "BACK",
        keyboard.Key.delete: "POWER",
    }

    def transmit_keys() -> asyncio.Queue[keyboard.Key | keyboard.KeyCode | None]:
        queue: asyncio.Queue[keyboard.Key | keyboard.KeyCode | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def on_press(key: keyboard.Key | keyboard.KeyCode | None) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, key)

        keyboard.Listener(on_press=on_press).start()
        return queue

    key_queue = transmit_keys()
    voice_task: asyncio.Task[None] | None = None
    voice_stop_event = asyncio.Event()
    while True:
        key = await key_queue.get()
        if key is None:
            continue
        if isinstance(key, keyboard.Key) and key in key_mappings:
            remote.send_key_command(key_mappings[key])
        if not isinstance(key, keyboard.KeyCode):
            continue
        if key.char == "q":
            remote.disconnect()
            return
        if key.char == "m":
            remote.send_key_command("MUTE")
        elif key.char == "+":
            remote.send_key_command("VOLUME_UP")
        elif key.char == "-":
            remote.send_key_command("VOLUME_DOWN")
        elif key.char == "y":
            remote.send_launch_app_command("https://www.youtube.com")
        elif key.char == "n":
            remote.send_launch_app_command("netflix://")
        elif key.char == "d":
            remote.send_launch_app_command("https://www.disneyplus.com")
        elif key.char == "a":
            remote.send_launch_app_command("https://app.primevideo.com")
        elif key.char == "k":
            # Launching by app ID (e.g. "org.xbmc.kodi") is currently unreliable
            # for many apps due to a Google Play Store change. Use a deep link
            # instead when the app has one.
            remote.send_launch_app_command("org.xbmc.kodi")
        elif key.char == "t":
            remote.send_text("Hello World!")
        elif key.char == "r":
            _record_voice_command(VOICE_FILE, voice_rate)
        elif key.char == "p":
            _play_voice_command(VOICE_FILE)
        elif key.char == "v":
            if voice_task is not None and not voice_task.done():
                print("Stopping voice recording")
                voice_stop_event.set()
                continue
            print("Starting voice recording. Press v again to stop. Auto stop after " + str(VOICE_STREAM_SECONDS) + "s")
            voice_stop_event.clear()
            voice_task = asyncio.get_running_loop().create_task(
                _stream_voice(remote, voice_stop_event, voice_rate, push_to_talk=push_to_talk)
            )
        elif key.char == "w":
            await _send_voice(VOICE_FILE, remote, push_to_talk=push_to_talk)


async def _host_from_zeroconf(timeout: float) -> str:
    def _async_on_service_state_change(
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if state_change is not ServiceStateChange.Added:
            return
        _ = asyncio.ensure_future(  # noqa: RUF006
            async_display_service_info(zeroconf, service_type, name)
        )

    async def async_display_service_info(zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        await info.async_request(zeroconf, 3000)
        if info:
            addresses = [f"{addr}:{cast('int', info.port)}" for addr in info.parsed_scoped_addresses()]
            print(f"  Name: {name}")
            print(f"  Addresses: {', '.join(addresses)}")
            if info.properties:
                print("  Properties:")
                for key, value in info.properties.items():
                    print(f"    {key!r}: {value!r}")
            else:
                print("  No properties")
        else:
            print("  No info")
        print()

    zc = AsyncZeroconf()
    services = ["_androidtvremote2._tcp.local."]
    print(f"\nBrowsing {services} service(s) for {timeout} seconds, press Ctrl-C to exit...\n")
    browser = AsyncServiceBrowser(zc.zeroconf, services, handlers=[_async_on_service_state_change])
    await asyncio.sleep(timeout)

    await browser.async_cancel()
    await zc.async_close()

    return input("Enter IP address of Android TV to connect to: ").split(":")[0]


async def _pair(remote: AndroidTVRemote) -> None:
    name, mac = await remote.async_get_name_and_mac()
    if input(f"Do you want to pair with {remote.host} {name} {mac} (this will turn on the Android TV)? y/n: ") != "y":
        sys.exit()
    await remote.async_start_pairing()
    while True:
        pairing_code = input("Enter pairing code: ")
        try:
            return await remote.async_finish_pairing(pairing_code)
        except InvalidAuth:
            _LOGGER.exception("Invalid pairing code")
            continue
        except ConnectionClosed:
            _LOGGER.exception("Initialize pair again")
            return await _pair(remote)


async def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", help="IP address of Android TV to connect to")
    parser.add_argument(
        "--certfile",
        help="filename that contains the client certificate in PEM format",
        default="cert.pem",
    )
    parser.add_argument(
        "--keyfile",
        help="filename that contains the private key in PEM format",
        default="key.pem",
    )
    parser.add_argument(
        "--client_name",
        help="shown on the Android TV during pairing",
        default="Android TV Remote demo",
    )
    parser.add_argument(
        "--scan_timeout",
        type=float,
        help="zeroconf scan timeout in seconds",
        default=3,
    )
    parser.add_argument(
        "--voice_rate",
        type=int,
        choices=VOICE_SAMPLE_RATES,
        help="sample rate in Hz for recording and streaming voice commands",
        default=VOICE_RATE,
    )
    parser.add_argument(
        "--voice_ptt",
        help="start voice commands with push-to-talk instead of the search key, at "
        + " or ".join(str(rate) for rate in VOICE_PUSH_TO_TALK_SAMPLE_RATES)
        + " Hz. Not every device offers it.",
        action="store_true",
    )
    parser.add_argument("-v", "--verbose", help="enable verbose logging", action="store_true")
    args = parser.parse_args()
    if args.voice_ptt and args.voice_rate not in VOICE_PUSH_TO_TALK_SAMPLE_RATES:
        parser.error(f"push-to-talk takes a sample rate of {VOICE_PUSH_TO_TALK_SAMPLE_RATES} Hz, not {args.voice_rate}")

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)

    host = args.host or await _host_from_zeroconf(args.scan_timeout)

    remote = AndroidTVRemote(
        args.client_name,
        args.certfile,
        args.keyfile,
        host,
        enable_voice=VOICE_ENABLED,
        enable_push_to_talk=args.voice_ptt,
    )

    if await remote.async_generate_cert_if_missing():
        _LOGGER.info("Generated new certificate")
        await _pair(remote)

    while True:
        try:
            await remote.async_connect()
            break
        except InvalidAuth:
            _LOGGER.exception("Need to pair again")
            await _pair(remote)
        except (CannotConnect, ConnectionClosed):
            _LOGGER.exception("Cannot connect, exiting")
            return

    remote.keep_reconnecting()

    _LOGGER.info("device_info: %s", remote.device_info)
    _LOGGER.info("is_on: %s", remote.is_on)
    _LOGGER.info("current_app: %s", remote.current_app)
    _LOGGER.info("volume_info: %s", remote.volume_info)
    _LOGGER.info("voice enabled: %s", remote.is_voice_enabled)
    _LOGGER.info("push-to-talk enabled: %s", remote.is_push_to_talk_enabled)

    def is_on_updated(is_on: bool) -> None:
        _LOGGER.info("Notified that is_on: %s", is_on)

    def current_app_updated(current_app: str) -> None:
        _LOGGER.info("Notified that current_app: %s", current_app)

    def volume_info_updated(volume_info: VolumeInfo) -> None:
        _LOGGER.info("Notified that volume_info: %s", volume_info)

    def is_available_updated(is_available: bool) -> None:
        _LOGGER.info("Notified that is_available: %s", is_available)

    remote.add_is_on_updated_callback(is_on_updated)
    remote.add_current_app_updated_callback(current_app_updated)
    remote.add_volume_info_updated_callback(volume_info_updated)
    remote.add_is_available_updated_callback(is_available_updated)

    await _bind_keyboard(remote, args.voice_rate, push_to_talk=args.voice_ptt)


async def _send_voice(wav_file: str, remote: AndroidTVRemote, *, push_to_talk: bool) -> None:
    """Send a WAV file as a voice command."""
    if not os.path.isfile(wav_file):
        _LOGGER.error("WAV file not found: %s", wav_file)
        return
    if not remote.is_voice_enabled:
        _LOGGER.warning("Voice feature is not enabled in the client or not supported on the device")
        return

    try:
        with wave.open(wav_file, "rb") as wf:
            if wf.getnchannels() != 1:
                _LOGGER.error("Only mono WAV files are supported")
                return
            if wf.getsampwidth() != 2:
                _LOGGER.error("Only 16-bit WAV files are supported")
                return
            sample_rate = wf.getframerate()
            rates = VOICE_PUSH_TO_TALK_SAMPLE_RATES if push_to_talk else VOICE_SAMPLE_RATES
            if sample_rate not in rates:
                _LOGGER.error("Only WAV files with a sample rate of %s Hz are supported", rates)
                return
            nframes = wf.getnframes()
            pcm_data = wf.readframes(nframes)

        _LOGGER.debug("Loaded WAV file '%s': rate=%d Hz, frames=%d, bytes=%d", wav_file, sample_rate, nframes, len(pcm_data))

        async with await remote.start_voice(sample_rate=sample_rate, push_to_talk=push_to_talk) as session:
            session.send_chunk(pcm_data)
    except FileNotFoundError:
        _LOGGER.exception("WAV file not found")
    except wave.Error:
        _LOGGER.exception("Invalid/unsupported WAV file %s", wav_file)
    except VoiceSessionInProgress:
        _LOGGER.warning("A voice session is already in progress")
    except PushToTalkNotEnabled:
        _LOGGER.warning("Push-to-talk is not enabled in the client or not offered by the device")
    except asyncio.TimeoutError:
        _LOGGER.warning("Timeout: could not start voice session")
    except Exception:
        _LOGGER.exception("Unexpected error in send_voice")


def _record_voice_command(wav_file: str, rate: int) -> None:
    """Record a WAV file from the default audio input at the given sample rate."""
    with wave.open(wav_file, "wb") as wf:
        p = pyaudio.PyAudio()
        wf.setnchannels(VOICE_CHANNELS)
        wf.setsampwidth(p.get_sample_size(VOICE_FORMAT))
        wf.setframerate(rate)

        def callback(in_data: bytes, frame_count: object, time_info: object, status: object) -> tuple[bytes | None, int]:
            wf.writeframes(in_data)
            return None, pyaudio.paContinue

        stream = p.open(format=VOICE_FORMAT, channels=VOICE_CHANNELS, rate=rate, input=True, stream_callback=callback)

        print("Recording " + str(VOICE_RECORD_SECONDS) + "s voice command to:", wav_file)
        start = time.time()
        while stream.is_active() and (time.time() - start) < VOICE_RECORD_SECONDS:
            time.sleep(0.1)
        print("Recording stopped")

        stream.close()
        p.terminate()


def _play_voice_command(wav_file: str) -> None:
    """Play a WAV file on the default audio output."""
    if not os.path.isfile(wav_file):
        _LOGGER.error("WAV file not found: %s", wav_file)
        return
    print("Playing back recorded voice command:", wav_file)
    with wave.open(wav_file, "rb") as wf:
        p = pyaudio.PyAudio()
        stream = p.open(
            format=p.get_format_from_width(wf.getsampwidth()), channels=wf.getnchannels(), rate=wf.getframerate(), output=True
        )

        chunk_size = 1024
        while len(data := wf.readframes(chunk_size)):
            stream.write(data)

        stream.close()
        p.terminate()


async def _stream_voice(remote: AndroidTVRemote, stop_event: asyncio.Event, rate: int, *, push_to_talk: bool) -> None:
    """Record from the default audio input at the given sample rate and stream as a voice command."""
    # 100 ms of audio per microphone callback
    chunk_size = rate // 10

    if not remote.is_voice_enabled:
        _LOGGER.warning("Voice feature is not enabled in the client or not supported on the device")
        return

    # Start a streaming voice session
    # Context manager calls session.end() automatically
    try:
        async with await remote.start_voice(sample_rate=rate, push_to_talk=push_to_talk) as session:
            if not remote.is_voice_enabled:
                _LOGGER.warning("Voice feature is not enabled in the client or not supported on the device")
                return

            loop = asyncio.get_running_loop()

            def callback(in_data: bytes, frame_count: object, time_info: object, status: object) -> tuple[bytes | None, int]:
                _LOGGER.debug("MIC callback: frame_count=%d, time_info=%s, status=%s", frame_count, time_info, status)
                loop.call_soon_threadsafe(session.send_chunk, in_data)
                return None, pyaudio.paContinue

            _LOGGER.info("Voice session established, opening microphone...")
            p = pyaudio.PyAudio()
            stream = p.open(
                format=VOICE_FORMAT,
                channels=VOICE_CHANNELS,
                rate=rate,
                input=True,
                frames_per_buffer=chunk_size,
                stream_callback=callback,
            )

            try:
                _LOGGER.info("Recording started, sending data to Android TV...")
                start = time.time()

                # Use run_in_executor to check stream status without blocking
                # Wait until timeout, stop_event is set, or stream becomes inactive
                while (time.time() - start) < VOICE_STREAM_SECONDS:
                    if stop_event.is_set():
                        _LOGGER.debug("Recording stopped by external event")
                        break

                    if not await loop.run_in_executor(None, stream.is_active):
                        _LOGGER.debug("Recording stopped: stream became inactive")
                        break

                    if session.closed:
                        _LOGGER.info("Recording stopped: the Android TV ended the voice session")
                        break

                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=0.25)
                        break
                    except asyncio.TimeoutError:
                        pass
            finally:
                print("Voice data sent, closing microphone")
                stream.close()
                p.terminate()
    except VoiceSessionInProgress:
        print("A voice session is already in progress.")
    except PushToTalkNotEnabled:
        print("Push-to-talk is not enabled in the client or not offered by the device.")
    except asyncio.TimeoutError as e:
        print("Timeout: could not start voice session.", e)


if __name__ == "__main__":
    asyncio.run(_main(), debug=True)
