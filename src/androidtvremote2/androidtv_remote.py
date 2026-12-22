"""Pairing and connecting to an Android TV for remotely sending commands to it."""

from __future__ import annotations

import asyncio
import ssl
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import aiofiles
from aiofiles import os as aos
from cryptography import x509

from .certificate_generator import generate_selfsigned_cert
from .const import LOGGER
from .exceptions import CannotConnect, ConnectionClosed, InvalidAuth
from .pairing import PairingProtocol
from .remote import VOICE_SESSION_TIMEOUT, RemoteProtocol
from .remotemessage_pb2 import RemoteDirection, RemoteKeyCode
from .voice_stream import VoiceStream

if TYPE_CHECKING:
    from collections.abc import Callable

    from .model import DeviceInfo, VolumeInfo


def _parse_name_and_mac(server_cert: x509.Certificate) -> tuple[str, str]:
    """Extract the name and MAC address from the subject of an Android TV certificate.

    NVIDIA SHIELD example:
    CN=atvremote/darcy/darcy/SHIELD Android TV/XX:XX:XX:XX:XX:XX
    Nexus Player example:
    dnQualifier=fugu/fugu/Nexus Player/CN=atvremote/XX:XX:XX:XX:XX:XX
    """
    common_name = server_cert.subject.get_attributes_for_oid(x509.OID_COMMON_NAME)
    common_name_str = str(common_name[0].value) if common_name else ""
    dn_qualifier = server_cert.subject.get_attributes_for_oid(x509.OID_DN_QUALIFIER)
    dn_qualifier_str = str(dn_qualifier[0].value) if dn_qualifier else ""
    common_name_parts = common_name_str.split("/")
    dn_qualifier_parts = dn_qualifier_str.split("/")
    if dn_qualifier_str:
        name = dn_qualifier_parts[-1]
    elif len(common_name_parts) > 1:
        name = common_name_parts[-2]
    else:
        # Unexpected subject, e.g. a common name without any "/" separator.
        name = common_name_str
    mac = common_name_parts[-1]
    return name, mac


def _load_cert_chain(certfile: str, keyfile: str) -> ssl.SSLContext:
    ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.VerifyMode.CERT_NONE
    ssl_context.load_cert_chain(certfile, keyfile)
    return ssl_context


class AndroidTVRemote:
    """Pairing and connecting to an Android TV for remotely sending commands to it."""

    def __init__(
        self,
        client_name: str,
        certfile: str,
        keyfile: str,
        host: str,
        api_port: int = 6466,
        pair_port: int = 6467,
        loop: asyncio.AbstractEventLoop | None = None,
        enable_ime: bool = True,
        enable_voice: bool = False,
        *,
        wake_port: int = 6465,
    ) -> None:
        """Initialize.

        :param client_name: client name. Will be shown on the Android TV during pairing.
        :param certfile: filename that contains the client certificate in PEM format.
        :param keyfile: filename that contains the private key in PEM format.
        :param host: IP address of the Android TV.
        :param api_port: port for connecting and sending commands.
        :param pair_port: port for pairing.
        :param loop: event loop. Used for connections and futures.
        :param enable_ime: Needed for getting current_app.
               Disable for devices that show 'Use keyboard on mobile device screen'.
        :param enable_voice: Enable sending voice commands to the device.
        :param wake_port: TCP wake port (advertised as ``wp`` over Zeroconf).
        """
        self._client_name = client_name
        self._certfile = certfile
        self._keyfile = keyfile
        self.host = host
        self._api_port = api_port
        self._pair_port = pair_port
        self.wake_port = wake_port
        self._loop = loop or asyncio.get_running_loop()
        self._enable_ime = enable_ime
        self._enable_voice = enable_voice
        self._transport: asyncio.Transport | None = None
        self._remote_message_protocol: RemoteProtocol | None = None
        self._pairing_message_protocol: PairingProtocol | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._turn_on_lock = asyncio.Lock()
        self._ssl_context: ssl.SSLContext | None = None
        self._is_on_updated_callbacks: list[Callable[[bool], None]] = []
        self._current_app_updated_callbacks: list[Callable[[str], None]] = []
        self._volume_info_updated_callbacks: list[Callable[[VolumeInfo], None]] = []
        self._is_available_updated_callbacks: list[Callable[[bool], None]] = []

        def is_on_updated(is_on: bool) -> None:
            for callback in self._is_on_updated_callbacks:
                callback(is_on)

        def current_app_updated(current_app: str) -> None:
            for callback in self._current_app_updated_callbacks:
                callback(current_app)

        def volume_info_updated(volume_info: VolumeInfo) -> None:
            for callback in self._volume_info_updated_callbacks:
                callback(volume_info)

        def is_available_updated(is_available: bool) -> None:
            for callback in self._is_available_updated_callbacks:
                callback(is_available)

        self._on_is_on_updated = is_on_updated
        self._on_current_app_updated = current_app_updated
        self._on_volume_info_updated = volume_info_updated
        self._on_is_available_updated = is_available_updated

    def _is_connected(self) -> bool:
        return self._remote_message_protocol is not None and not self._remote_message_protocol.on_con_lost.done()

    @property
    def is_on(self) -> bool | None:
        """Whether the Android TV is on or off."""
        if not self._remote_message_protocol:
            return None
        return self._remote_message_protocol.is_on

    @property
    def current_app(self) -> str | None:
        """Current app in the foreground on the Android TV. E.g. 'com.google.android.youtube.tv'."""
        if not self._remote_message_protocol:
            return None
        return self._remote_message_protocol.current_app

    @property
    def device_info(self) -> DeviceInfo | None:
        """Device info (manufacturer, model, sw_version)."""
        if not self._remote_message_protocol:
            return None
        return self._remote_message_protocol.device_info

    @property
    def volume_info(self) -> VolumeInfo | None:
        """Volume info (level, max, muted)."""
        if not self._remote_message_protocol:
            return None
        return self._remote_message_protocol.volume_info

    @property
    def is_voice_enabled(self) -> bool | None:
        """Whether voice commands are enabled on the Android TV.

        Depends on the requested feature at AndroidTVRemote initialization and the supported
        features of the device.
        """
        if not self._remote_message_protocol:
            return None
        return self._remote_message_protocol.is_voice_enabled

    def add_is_on_updated_callback(self, callback: Callable[[bool], None]) -> None:
        """Add a callback for when is_on is updated."""
        self._is_on_updated_callbacks.append(callback)

    def remove_is_on_updated_callback(self, callback: Callable[[bool], None]) -> None:
        """Remove a callback previously added via add_is_on_updated_callback.

        :raises ValueError: if callback not previously added.
        """
        self._is_on_updated_callbacks.remove(callback)

    def add_current_app_updated_callback(self, callback: Callable[[str], None]) -> None:
        """Add a callback for when current_app is updated."""
        self._current_app_updated_callbacks.append(callback)

    def remove_current_app_updated_callback(self, callback: Callable[[str], None]) -> None:
        """Remove a callback previously added via add_current_app_updated_callback.

        :raises ValueError: if callback not previously added.
        """
        self._current_app_updated_callbacks.remove(callback)

    def add_volume_info_updated_callback(self, callback: Callable[[VolumeInfo], None]) -> None:
        """Add a callback for when volume_info is updated."""
        self._volume_info_updated_callbacks.append(callback)

    def remove_volume_info_updated_callback(self, callback: Callable[[VolumeInfo], None]) -> None:
        """Remove a callback previously added via add_volume_info_updated_callback.

        :raises ValueError: if callback not previously added.
        """
        self._volume_info_updated_callbacks.remove(callback)

    def add_is_available_updated_callback(self, callback: Callable[[bool], None]) -> None:
        """Add a callback for when the Android TV is ready to receive commands or is unavailable."""
        self._is_available_updated_callbacks.append(callback)

    def remove_is_available_updated_callback(self, callback: Callable[[bool], None]) -> None:
        """Remove a callback previously added via add_is_available_updated_callback.

        :raises ValueError: if callback not previously added.
        """
        self._is_available_updated_callbacks.remove(callback)

    async def async_generate_cert_if_missing(self) -> bool:
        """Generate client certificate and private key if missing.

        :returns: True if a new certificate was generated.
        """
        if await aos.path.isfile(self._certfile) and await aos.path.isfile(self._keyfile):
            return False
        cert_pem, key_pem = generate_selfsigned_cert(self._client_name)
        async with aiofiles.open(self._certfile, "w", encoding="utf-8") as out:
            await out.write(cert_pem.decode("utf-8"))
        async with aiofiles.open(self._keyfile, "w", encoding="utf-8") as out:
            await out.write(key_pem.decode("utf-8"))
        # The cached context, if any, was loaded from the previous certificate.
        self._ssl_context = None
        return True

    async def _create_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context:
            return self._ssl_context
        try:
            ssl_context = await self._loop.run_in_executor(None, _load_cert_chain, self._certfile, self._keyfile)
        except FileNotFoundError as exc:
            LOGGER.debug("Missing certificate. Error: %s", exc)
            raise InvalidAuth from exc
        self._ssl_context = ssl_context
        return self._ssl_context

    async def _async_wake(self, wake_timeout: float = 5.0) -> bool:
        port = self.wake_port
        ssl_context = await self._create_ssl_context()
        on_con_lost = self._loop.create_future()
        on_remote_started = self._loop.create_future()
        LOGGER.debug("Connecting to wake port %s:%s", self.host, port)
        try:
            _, protocol = await asyncio.wait_for(
                self._loop.create_connection(
                    lambda: RemoteProtocol(
                        on_con_lost,
                        on_remote_started,
                        lambda _is_on: None,
                        lambda _app: None,
                        lambda _vol: None,
                        self._loop,
                        enable_ime=False,
                        enable_voice=False,
                    ),
                    self.host,
                    port,
                    ssl=ssl_context,
                ),
                timeout=wake_timeout,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            LOGGER.debug("Couldn't connect to wake port %s:%s. Error: %s", self.host, port, exc)
            if isinstance(exc, ssl.SSLError):
                raise InvalidAuth("Need to pair") from exc
            raise CannotConnect(f"Couldn't connect to {self.host}:{port}") from exc

        try:
            done, _ = await asyncio.wait(
                (on_con_lost, on_remote_started), timeout=wake_timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                raise CannotConnect(f"Timed out waiting for wake port {self.host}:{port}")
            if on_con_lost.done():
                con_lost_exc = on_con_lost.result()
                LOGGER.debug("Wake port %s:%s closed before remote started: %s", self.host, port, con_lost_exc)
                if isinstance(con_lost_exc, ssl.SSLError):
                    raise InvalidAuth("Need to pair again") from con_lost_exc
                raise ConnectionClosed("Connection closed") from con_lost_exc

            if protocol.is_on:
                LOGGER.debug("Wake port %s:%s reports remote_start.started=True; skipping POWER", self.host, port)
                return False

            LOGGER.debug("Wake port %s:%s reports remote_start.started=False; sending POWER", self.host, port)
            protocol.send_key_command(RemoteKeyCode.KEYCODE_POWER)
            # Wait briefly for the POWER command to flush (or for the wake port to close).
            await asyncio.wait((on_con_lost,), timeout=0.5)
            return True
        finally:
            protocol.close()

    async def _async_connect_with_retry(self, connect_timeout: float) -> None:
        deadline = self._loop.time() + connect_timeout
        delay = 0.5
        last_exc: Exception | None = None
        while True:
            if self._is_connected():
                return
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self.async_connect(), timeout=min(3.0, remaining))
            except InvalidAuth:
                raise
            except (CannotConnect, ConnectionClosed, asyncio.TimeoutError) as exc:
                last_exc = exc
                LOGGER.debug("Waiting for %s:%s after wake (%s); retrying in %.1fs", self.host, self._api_port, exc, delay)
                sleep_time = min(delay, max(0.0, deadline - self._loop.time()))
                if sleep_time <= 0:
                    break
                await asyncio.sleep(sleep_time)
                delay = min(delay * 1.5, 2.0)
            else:
                return

        if isinstance(last_exc, (CannotConnect, ConnectionClosed)):
            raise last_exc
        raise CannotConnect(f"Timed out connecting to {self.host}:{self._api_port}") from last_exc

    async def async_turn_on(self, connect_timeout: float = 15.0) -> None:
        """Turn the Android TV on, waking it via the wake port if disconnected.

        The device must already be paired from a previous session.

        :param connect_timeout: maximum seconds to wait for the API port after waking.
        :raises CannotConnect: if neither the wake port nor the API port is reachable.
        :raises ConnectionClosed: if the connection is lost before the remote is ready.
        :raises InvalidAuth: if pairing is needed first or the certificate is rejected.
        """
        async with self._turn_on_lock:
            if self._is_connected():
                if not self.is_on:
                    self.send_key_command(RemoteKeyCode.KEYCODE_POWER)
                return

            try:
                sent_power = await self._async_wake()
            except InvalidAuth:
                raise
            except (CannotConnect, ConnectionClosed) as wake_exc:
                LOGGER.debug(
                    "Wake port %s:%s unavailable (%s); trying API port %s directly",
                    self.host,
                    self.wake_port,
                    wake_exc,
                    self._api_port,
                )
                try:
                    await self.async_connect()
                except InvalidAuth:
                    raise
                except (CannotConnect, ConnectionClosed):
                    raise wake_exc from None
                self._on_is_available_updated(True)
                if not self.is_on:
                    self.send_key_command(RemoteKeyCode.KEYCODE_POWER)
                return

            await self._async_connect_with_retry(connect_timeout)
            self._on_is_available_updated(True)
            if not sent_power and not self.is_on:
                self.send_key_command(RemoteKeyCode.KEYCODE_POWER)

    async def async_connect(self) -> None:
        """Connect to an Android TV.

        :raises CannotConnect: if couldn't connect, e.g. invalid IP address.
        :raises ConnectionClosed: if connection was lost while waiting for the remote to start.
        :raises InvalidAuth: if pairing is needed first.
        """
        async with self._connect_lock:
            await self._async_connect()

    async def _async_connect(self) -> None:
        ssl_context = await self._create_ssl_context()
        if self._remote_message_protocol:
            self._remote_message_protocol.close()
        on_con_lost = self._loop.create_future()
        on_remote_started = self._loop.create_future()
        try:
            (
                self._transport,
                self._remote_message_protocol,
            ) = await self._loop.create_connection(
                lambda: RemoteProtocol(
                    on_con_lost,
                    on_remote_started,
                    self._on_is_on_updated,
                    self._on_current_app_updated,
                    self._on_volume_info_updated,
                    self._loop,
                    self._enable_ime,
                    self._enable_voice,
                ),
                self.host,
                self._api_port,
                ssl=ssl_context,
            )
        except OSError as exc:
            LOGGER.debug("Couldn't connect to %s:%s. Error: %s", self.host, self._api_port, exc)
            if isinstance(exc, ssl.SSLError):
                raise InvalidAuth("Need to pair") from exc
            raise CannotConnect(f"Couldn't connect to {self.host}:{self._api_port}") from exc

        try:
            await asyncio.wait((on_con_lost, on_remote_started), return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            self._remote_message_protocol.close()
            self._remote_message_protocol = None
            raise
        if on_con_lost.done():
            self._remote_message_protocol.close()
            self._remote_message_protocol = None
            con_lost_exc = on_con_lost.result()
            LOGGER.debug(
                "Couldn't connect to %s:%s. Error: %s",
                self.host,
                self._api_port,
                con_lost_exc,
            )
            if isinstance(con_lost_exc, ssl.SSLError):
                raise InvalidAuth("Need to pair again") from con_lost_exc
            raise ConnectionClosed("Connection closed") from con_lost_exc

    async def _async_reconnect(self, invalid_auth_callback: Callable[[], None] | None = None) -> None:
        while True:
            if self._remote_message_protocol is not None:
                exc = await self._remote_message_protocol.on_con_lost
                self._on_is_available_updated(False)
                LOGGER.debug("Disconnected from %s. Error: %s", self.host, exc)
            delay_seconds = 0.1
            LOGGER.debug("Trying to reconnect to %s in %s seconds", self.host, delay_seconds)
            while True:
                await asyncio.sleep(delay_seconds)
                async with self._connect_lock:
                    if self._is_connected():
                        break
                    try:
                        await self._async_connect()
                        self._on_is_available_updated(True)
                        break
                    except (CannotConnect, ConnectionClosed) as exc:
                        delay_seconds = min(2 * delay_seconds, 30)
                        LOGGER.debug(
                            "Couldn't reconnect to %s. Will retry in %s seconds. Error: %s",
                            self.host,
                            delay_seconds,
                            exc,
                        )
                    except InvalidAuth as exc:
                        LOGGER.debug(
                            "Couldn't reconnect to %s. Won't retry. Error: %s",
                            self.host,
                            exc,
                        )
                        if invalid_auth_callback:
                            invalid_auth_callback()
                        return

    def keep_reconnecting(self, invalid_auth_callback: Callable[[], None] | None = None) -> None:
        """Create a task to keep reconnecting whenever connection is lost."""
        if self._reconnect_task:
            self._reconnect_task.cancel()
        self._reconnect_task = self._loop.create_task(self._async_reconnect(invalid_auth_callback))

    def disconnect(self) -> None:
        """Disconnect any open connections."""
        if self._reconnect_task:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if self._remote_message_protocol:
            self._remote_message_protocol.close()
            self._remote_message_protocol = None
        if self._pairing_message_protocol:
            if self._pairing_message_protocol.transport:
                self._pairing_message_protocol.transport.close()
            self._pairing_message_protocol = None

    async def async_get_name_and_mac(self) -> tuple[str, str]:
        """Connect to the Android TV and get its name and MAC address from its certificate.

        :raises CannotConnect: if couldn't connect, e.g. invalid IP address.
        """
        ssl_context = await self._create_ssl_context()
        try:
            _, writer = await asyncio.open_connection(self.host, self._pair_port, ssl=ssl_context)
        except OSError as exc:
            LOGGER.debug("Couldn't connect to %s:%s. %s", self.host, self._pair_port, exc)
            raise CannotConnect from exc
        server_cert_bytes = writer.transport.get_extra_info("ssl_object").getpeercert(True)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError as exc:
            LOGGER.debug("Error closing connection to %s:%s. %s", self.host, self._pair_port, exc)
        return _parse_name_and_mac(x509.load_der_x509_certificate(server_cert_bytes))

    async def async_start_pairing(self) -> None:
        """Start the pairing process.

        :raises CannotConnect: if couldn't connect, e.g. invalid IP address.
        :raises ConnectionClosed: if connection was lost.
        """
        self.disconnect()
        ssl_context = await self._create_ssl_context()
        on_con_lost = self._loop.create_future()
        try:
            (
                _,
                self._pairing_message_protocol,
            ) = await self._loop.create_connection(
                lambda: PairingProtocol(
                    on_con_lost,
                    self._client_name,
                    self._certfile,
                    self._loop,
                ),
                self.host,
                self._pair_port,
                ssl=ssl_context,
            )
        except OSError as exc:
            LOGGER.debug("Couldn't connect to %s:%s. %s", self.host, self._pair_port, exc)
            raise CannotConnect from exc
        await self._pairing_message_protocol.async_start_pairing()

    async def async_finish_pairing(self, pairing_code: str) -> None:
        """Finish the pairing process.

        :param pairing_code: pairing code shown on the Android TV.
        :raises ConnectionClosed: if connection was lost, e.g. user pressed cancel on the Android TV.
        :raises InvalidAuth: if pairing was unsuccessful.
        """
        if not self._pairing_message_protocol:
            LOGGER.debug("Called async_finish_pairing after disconnect")
            raise ConnectionClosed("Called async_finish_pairing after disconnect")
        await self._pairing_message_protocol.async_finish_pairing(pairing_code)
        self.disconnect()

    def send_key_command(self, key_code: int | str, direction: int | str = RemoteDirection.SHORT) -> None:
        """Send a key press to Android TV.

        This does not block; it buffers the data and arranges for it to be sent out asynchronously.

        :param key_code: int (e.g. 26) or str (e.g. "KEYCODE_POWER" or just "POWER") from the enum
                         RemoteKeyCode in remotemessage.proto or str prefixed with "text:" to pass
                         to send_text.
        :param direction: "SHORT" (default) or "START_LONG" or "END_LONG".
        :raises ValueError: if key_code in str or direction isn't known.
        :raises ConnectionClosed: if client is disconnected.
        """
        if not self._remote_message_protocol:
            LOGGER.debug("Called send_key_command after disconnect")
            raise ConnectionClosed("Called send_key_command after disconnect")
        self._remote_message_protocol.send_key_command(key_code, direction)

    def send_text(self, text: str) -> None:
        """Send text to Android TV.

        :param text: text to be sent.
        :raises ConnectionClosed: if client is disconnected.
        :may not work as expected if virtual keyboard is present on the Android TV screen
        """
        if not self._remote_message_protocol:
            LOGGER.debug("Called send_text after disconnect")
            raise ConnectionClosed("Called send_text after disconnect")
        self._remote_message_protocol.send_text(text)

    def send_launch_app_command(self, app_link_or_app_id: str) -> None:
        """Launch an app on Android TV.

        This does not block; it buffers the data and arranges for it to be sent out asynchronously.

        :raises ConnectionClosed: if client is disconnected.
        """
        if not self._remote_message_protocol:
            LOGGER.debug("Called send_launch_app_command after disconnect")
            raise ConnectionClosed("Called send_launch_app_command after disconnect")
        prefix = "" if urlparse(app_link_or_app_id).scheme else "market://launch?id="
        self._remote_message_protocol.send_launch_app_command(f"{prefix}{app_link_or_app_id}")

    async def start_voice(self, timeout: float = VOICE_SESSION_TIMEOUT) -> VoiceStream:
        """Start a streaming voice session.

        A ``VoiceStream`` session wrapper is returned if the voice session can be established
        within the given timeout. The session needs to be closed with ``end()`` (or through the
        asynchronous context manager) before a new session is started.

        :param timeout: optional timeout for session readiness. Defaults to 2 seconds.
        :raises ConnectionClosed: if client is disconnected.
        :raises VoiceSessionInProgress: if a voice session is already in progress.
        :raises asyncio.TimeoutError: if the device does not begin voice in time.
        """
        if not self._remote_message_protocol:
            LOGGER.debug("Called start_voice after disconnect")
            raise ConnectionClosed("Called start_voice after disconnect")
        session_id = await self._remote_message_protocol.start_voice(timeout)
        return VoiceStream(self._remote_message_protocol, session_id)
