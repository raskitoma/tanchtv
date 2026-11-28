"""Remote-control drivers for TanchTV ports.

Each port has a capture card (video) and a device (the thing plugged into it) that we control over the
network. The driver depends on the device type:

  androidtv  Android TV / Google TV / NVIDIA Shield — Android TV Remote protocol v2 (androidtvremote2),
             paired with a 6-character code shown on the TV; optional ADB fallback.
  firetv     Amazon Fire TV — ADB over the network (Fire TV doesn't speak Google's remote protocol);
             "pairing" = accepting the "Allow debugging?" prompt on the TV.
  appletv    Apple TV — pyatv (AirPlay + Companion protocols), paired with a PIN shown on the TV.

All drivers share the same small interface (key / text / launch / pair_start / pair_finish / status), so
the web UI and API don't care which kind of device is on a port.
"""

import asyncio
import json
import logging
import random
import shlex
import time
from functools import wraps
from pathlib import Path
from urllib.parse import quote

log = logging.getLogger("tanchtv.remotes")

KINDS = {
    "androidtv": "Android TV / Google TV",
    "firetv": "Fire TV",
    "appletv": "Apple TV",
}

# Buttons the UI may send (names without KEYCODE_).
KEYS = {
    "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_CENTER", "BACK", "HOME", "MENU",
    "MEDIA_PLAY_PAUSE", "MEDIA_NEXT", "MEDIA_PREVIOUS", "MEDIA_FAST_FORWARD", "MEDIA_REWIND",
    "MEDIA_STOP", "VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE", "POWER", "SLEEP", "WAKEUP",
    "SETTINGS", "SEARCH", "DEL", "ENTER", "CHANNEL_UP", "CHANNEL_DOWN", "GUIDE", "INFO",
    "CAPTIONS", "PROG_RED", "PROG_GREEN", "PROG_YELLOW", "PROG_BLUE",
}

# App shortcuts: per device type a launch target (Android TV: (deep link, package); Fire TV: package;
# Apple TV: bundle id).
APPS = {
    "youtube": {"name": "YouTube", "androidtv": ("vnd.youtube://", "com.google.android.youtube.tv"),
                "firetv": "com.amazon.firetv.youtube", "appletv": "com.google.ios.youtube"},
    "netflix": {"name": "Netflix", "androidtv": ("https://www.netflix.com/title", "com.netflix.ninja"),
                "firetv": "com.netflix.ninja", "appletv": "com.netflix.Netflix"},
    "plex": {"name": "Plex", "androidtv": ("plex://", "com.plexapp.android"),
             "firetv": "com.plexapp.android", "appletv": "com.plexapp.plex"},
    "disney": {"name": "Disney+", "androidtv": ("https://www.disneyplus.com", "com.disney.disneyplus"),
               "firetv": "com.disney.disneyplus", "appletv": "com.disney.disneyplus"},
    "prime": {"name": "Prime Video", "androidtv": ("https://app.primevideo.com", "com.amazon.amazonvideo.livingroom"),
              "firetv": "com.amazon.firebat", "appletv": "com.amazon.aiv.AIVApp"},
    "twitch": {"name": "Twitch", "androidtv": ("twitch://open", "tv.twitch.android.app"),
               "firetv": "tv.twitch.android.viewer", "appletv": "tv.twitch"},
}


YOUTUBE_ATV = "com.google.android.youtube.tv"


class RemoteError(Exception):
    """Something the user should see (not reachable, not supported, wrong code…)."""


class _ConnectionUnavailable(RemoteError):
    """A transport is unavailable and another transport can be tried."""

    def __init__(self, message, *, attempted=False):
        super().__init__(message)
        self.attempted = attempted


class _TypingUnavailable(RemoteError):
    """Android TV could not accept text over the input method."""


class _AdbApprovalRequired(RemoteError):
    """The TV requires explicit ADB authorization."""


def _command_timeout(exc):
    from adb_shell.exceptions import AdbTimeoutError
    from pyatv.exceptions import OperationTimeoutError

    while exc is not None:
        if isinstance(exc, (TimeoutError, OperationTimeoutError, AdbTimeoutError)):
            return True
        exc = exc.__cause__
    return False


def _connection_error(exc):
    from androidtvremote2 import CannotConnect, ConnectionClosed
    from pyatv import exceptions as atv_errors

    while exc is not None:
        message = str(exc).strip().lower()
        if isinstance(exc, (NotImplementedError, atv_errors.CommandError, ValueError, TypeError, LookupError)):
            return False
        if isinstance(exc, (OSError, _ConnectionUnavailable, CannotConnect, ConnectionClosed,
                            atv_errors.ConnectionLostError, atv_errors.ConnectionFailedError,
                            atv_errors.BlockedStateError, atv_errors.OperationTimeoutError)):
            return True
        if not message and isinstance(exc, (AssertionError, RuntimeError)):
            return True
        # Companion prefixes device rejections with "Command failed:".
        if isinstance(exc, (RuntimeError, atv_errors.InvalidStateError, atv_errors.ProtocolError)) and (
            not message.startswith("command failed:") and any(hint in message for hint in (
                "not connected", "connection closed", "connection is closed", "connection lost",
                "transport closed", "transport is closed", "socket closed", "socket.send()",
                "failed to send", "connection has been lost",
            ))
        ):
            return True
        exc = exc.__cause__
    return False


def remote_error_detail(exc, *, sensitive=False, credentials=()):
    from pyatv import exceptions as atv_errors

    if sensitive or isinstance(exc, (atv_errors.AuthenticationError, atv_errors.InvalidCredentialsError,
                                     atv_errors.PairingError)):
        return "[redacted]"
    message = str(exc)
    if any(word in message.lower() for word in ("credential", "password", "private key", "token")):
        return "[redacted]"
    for credential in credentials:
        if isinstance(credential, str) and credential:
            message = message.replace(credential, "[redacted]")
    return " ".join(message.splitlines())[:200]


def _pairing_action(fn):
    @wraps(fn)
    async def run(self, *args, **kwargs):
        async with self._connection_lock:
            if self._stopped:
                raise RemoteError("This remote was stopped.")
            return await fn(self, *args, **kwargs)
    return run


# ======================================================================================
class BaseRemote:
    kind = ""
    connect_timeout = 10
    health_interval = 15
    stable_connection_seconds = 60
    unsupported: set[str] = set()      # keys this device type can't do
    pairing_help = ""

    def __init__(self, port: dict, data_dir: Path, store):
        self.port = port
        self.host = (port.get("host") or "").strip()
        self.dir = data_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.store = store                 # callable(dict) -> persist creds/flags for this port
        self.state = "starting" if self.host else "no_host"
        self.error = ""
        self._task = None
        self._wake = asyncio.Event()
        self._stopped = False

        self._connection_lock = asyncio.Lock()
        self._attempts = 0
        self._connected_at = None
        self._retry_at = 0
        self._force_retry_at = 0
        self._outage_since = time.monotonic()
        self._recovery_pending = False
        self._health_failures = 0
        self.last_ok = None
        self.reconnects = 0

    async def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        self._stopped = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._connection_lock:
            await self._close()

    async def _close(self):
        pass

    def _transition(self, state, reason):
        if self.state != state:
            log.info("Remote port %s (%s): %s → %s (%s, attempts=%d, elapsed=%.1fs)",
                     self.port.get("id"), self.kind, self.state, state, reason, self._attempts,
                     time.monotonic() - self._outage_since)
            self.state = state

    def _dead(self, reason):
        if self._stopped or self.state != "connected":
            return
        self._reset_backoff_if_stable()
        if self._attempts:
            self._retry_at = self._force_retry_at = self._backoff_deadline()
        self._outage_since = time.monotonic()
        self._recovery_pending = True
        self.error = "The remote connection was lost."
        self._transition("reconnecting", reason)
        self.poke()

    def _connected(self):
        self._transition("connected", "connection ready")
        if self._recovery_pending:
            self.reconnects += 1
        self._recovery_pending = False
        self._connected_at = time.monotonic()
        self._retry_at = self._force_retry_at = self._health_failures = 0
        self.last_ok = time.time()
        self.error = ""

    def _reset_backoff_if_stable(self):
        if (self._connected_at is not None
                and time.monotonic() - self._connected_at >= self.stable_connection_seconds):
            self._attempts = 0

    def _backoff_deadline(self):
        backoff = min(30, 2 ** min(self._attempts - 1, 5))
        return time.monotonic() + backoff + random.uniform(0, 0.25)

    def _can_connect(self):
        return not self._stopped and self.host and self.state in (
            "starting", "reconnecting", "unreachable", "disconnected"
        )

    async def _reconnect(self, *, force=False):
        # The supervisor and commands share this lock, including any outstanding send.
        retry_at = self._force_retry_at if force else self._retry_at
        if not self._can_connect() or time.monotonic() < retry_at:
            return
        starting = self.state == "starting"
        if starting:
            self._outage_since = time.monotonic()
        self._attempts += 1
        try:
            async with asyncio.timeout(self.connect_timeout):
                await self._close()
                if await self._connect():
                    self._check_transport()
                    # A successful startup leaves the first reconnect immediate.
                    if starting:
                        self._attempts -= 1
                    self._connected()
                    return
        except asyncio.CancelledError:
            try:
                await self._close()
            except Exception:
                pass
            raise
        except Exception as exc:
            log.debug("Remote port %s (%s) reconnect failed: %s: %s",
                      self.port.get("id"), self.kind, type(exc).__name__,
                      remote_error_detail(exc, credentials=getattr(self, "creds", {}).values()))
            self.error = self._connect_error(exc)
            self._transition("unreachable", "connection attempt failed")
            self._retry_at = self._backoff_deadline()
            self._force_retry_at = time.monotonic() + 2
            try:
                async with asyncio.timeout(1):
                    await self._close()
            except Exception:
                pass

    def _connect_error(self, exc):
        return "Could not connect to the remote (" + type(exc).__name__ + ")."

    async def _loop(self):
        while not self._stopped:
            async with self._connection_lock:
                if self.state == "connected":
                    try:
                        async with asyncio.timeout(3):
                            await self._health_check()
                    except _ConnectionUnavailable:
                        self._dead("transport closed")
                    except Exception:
                        self._health_failures += 1
                        if self._health_failures >= 2:
                            self._dead("health checks failed")
                    else:
                        if self.state == "connected":
                            self._reset_backoff_if_stable()
                            self.last_ok = time.time()
                            self._health_failures = 0
                # Consume wakes from the health check before acting on the current state.
                self._wake.clear()
                await self._reconnect()
            delay = max(0, self._retry_at - time.monotonic()) if self._can_connect() else self.health_interval
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    def poke(self):
        self._wake.set()

    async def _connect(self):
        raise NotImplementedError

    def _check_transport(self):
        pass

    async def _health_check(self):
        self._check_transport()

    async def _send(self, command, *, replay=True):
        async with self._connection_lock:
            if self._stopped:
                raise RemoteError("This remote was stopped.")
            await self._reconnect(force=True)
            self.require_connected()
            tried_send = False
            for attempt in range(2):
                if self._stopped:
                    raise RemoteError("This remote was stopped.")
                sending = False
                try:
                    self._check_transport()
                    sending = True
                    async with asyncio.timeout(10):
                        result = await command()
                except Exception as exc:
                    if sending and _command_timeout(exc):
                        self._dead("command timed out")
                        raise RemoteError("The command timed out; try again") from None
                    if not _connection_error(exc):
                        raise
                    self._dead("command lost its connection")
                    if sending and (tried_send or not replay):
                        raise RemoteError("The remote connection was lost during the command.") from None
                    if attempt:
                        raise _ConnectionUnavailable("The remote connection is closed.",
                                                     attempted=tried_send) from None
                    tried_send = sending
                    await self._reconnect(force=True)
                    try:
                        self.require_connected()
                    except _ConnectionUnavailable as unavailable:
                        unavailable.attempted = tried_send
                        raise unavailable from None
                else:
                    self.last_ok = time.time()
                    return result

    # actions
    async def key(self, key: str, direction: str = "SHORT") -> str:
        raise NotImplementedError

    async def text(self, text: str) -> str:
        raise RemoteError("Typing isn't supported on this device.")

    async def launch(self, app_id: str) -> str:
        raise NotImplementedError

    async def pair_start(self) -> dict:
        raise NotImplementedError

    async def pair_finish(self, code: str) -> dict:
        raise RemoteError("This device doesn't use a pairing code.")

    def info(self) -> dict:
        return {}

    def status(self, admin: bool) -> dict:
        s = {"remote": self.state}
        if admin:
            s.update(self.info())
            s.update(kind=self.kind, unsupported=sorted(self.unsupported), host=self.host,
                     remote_error=self.error, pairing_help=self.pairing_help,
                     last_ok=self.last_ok, reconnects=self.reconnects,
                     retry_in=max(0, self._retry_at - time.monotonic()) if self._can_connect() else 0)
        return s

    def require_connected(self):
        if self.state != "connected":
            msg = {"needs_pairing": "This device isn't paired yet (Settings → Ports).",
                   "pairing": "Pairing is in progress.", "no_host": "No device address set (Settings → Ports)."}
            raise _ConnectionUnavailable(msg.get(self.state, "The device isn't reachable right now."))


# ======================================================================================
class AdbMixin:
    """ADB over TCP (adb-shell). Key stored per port in <data>/adbkey."""

    adb = None
    adb_state = "off"
    adb_error = ""

    async def _open_adb(self, auth_timeout):
        from adb_shell.adb_device_async import AdbDeviceTcpAsync
        from adb_shell.auth.keygen import keygen
        from adb_shell.auth.sign_pythonrsa import PythonRSASigner
        from adb_shell.exceptions import DeviceAuthError

        key = self.dir / "adbkey"
        if not key.exists():
            keygen(str(key))
        signer = PythonRSASigner(Path(str(key) + ".pub").read_text(), key.read_text())
        self.adb = AdbDeviceTcpAsync(self.host, 5555, default_transport_timeout_s=9.0)
        self.adb_state = "connecting" if (self.dir / "adb_ok").exists() else "awaiting_approval"
        self.adb_error = ""
        approval_requested = False

        def request_approval(_):
            nonlocal approval_requested
            approval_requested = True

        try:
            if not await self.adb.connect(rsa_keys=[signer], auth_timeout_s=auth_timeout,
                                          auth_callback=request_approval):
                raise DeviceAuthError("ADB approval required.")
            (self.dir / "adb_ok").touch()
        except Exception as exc:
            if approval_requested or isinstance(exc, DeviceAuthError):
                error = _AdbApprovalRequired("Choose “Allow” on the TV and try again.")
            elif isinstance(exc, ConnectionRefusedError):
                error = RemoteError("Turn on ADB debugging on the TV.")
            else:
                error = RemoteError("Could not connect over ADB. Check debugging and approve TanchTV on the TV.")
            await self.adb_close()
            self.adb_state = "error"
            self.adb_error = str(error)
            raise error from exc
        self.adb_state = "connected"

    async def adb_close(self):
        dev, self.adb = self.adb, None
        if self.adb_state != "error":
            self.adb_state = "off"
        if dev is not None:
            await dev.close()

    async def adb_shell(self, cmd: str, *, replay=True) -> str:
        from adb_shell.exceptions import AdbCommandFailureException

        async def send():
            try:
                return await self.adb.shell(cmd, timeout_s=9)
            except AdbCommandFailureException:
                raise RemoteError("The TV rejected the ADB command.") from None
            except Exception as exc:
                raise _ConnectionUnavailable("The ADB connection was lost.") from exc

        return await self._send(send, replay=replay)

    async def adb_key(self, key: str, direction: str, *, replay=True):
        if direction == "END_LONG":
            return
        press = "--longpress " if direction == "START_LONG" else ""
        await self.adb_shell(f"input keyevent {press}KEYCODE_{key}",
                             replay=replay and key not in ("POWER", "SLEEP", "WAKEUP"))

    async def adb_text(self, text: str):
        await self.adb_shell("input text " + shlex.quote(text.replace(" ", "%s")))

    async def adb_launch(self, package: str):
        await self.adb_shell(f"monkey -p {shlex.quote(package)} 1")


# ======================================================================================
class AndroidTVRemote(BaseRemote):
    kind = "androidtv"
    pairing_help = ("Press “Start pairing”: a 6-character code appears on the TV (you'll see it in the picture). "
                    "Type it here.")

    def __init__(self, port, data_dir, store):
        super().__init__(port, data_dir, store)
        self.atv = None
        self.adb_enabled = bool(port.get("adb_enabled"))
        # ADB has an independent transport and backoff. Its health must not change the Shield state.
        self._adb_remote = FireTVRemote(port, data_dir, store)
        self._adb_remote.kind = "adb"

    async def start(self):
        if self.host:
            from androidtvremote2 import AndroidTVRemote as _ATV
            self.atv = _ATV("TanchTV", str(self.dir / "atv_cert.pem"), str(self.dir / "atv_key.pem"), self.host)
            self.atv.add_is_available_updated_callback(self._on_available)
            await self.atv.async_generate_cert_if_missing()
        if self.adb_enabled:
            await self._adb_remote.start()
        await super().start()

    async def stop(self):
        await asyncio.gather(super().stop(), self._adb_remote.stop())

    def _on_available(self, ok):
        if not ok:
            self._dead("Android TV reported a disconnect")

    def _invalid_auth(self):
        if self.state == "connected":
            self._dead("Android TV rejected the connection")

    async def _close(self):
        if self.atv:
            task = self.atv._reconnect_task
            self.atv.disconnect()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

    async def _connect(self):
        from androidtvremote2 import InvalidAuth
        try:
            await self.atv.async_connect()
        except InvalidAuth:
            self.error = "The device rejected the stored pairing. Pair again."
            self._transition("needs_pairing", "pairing required")
            return False
        self.atv.keep_reconnecting(self._invalid_auth)
        self.atv._reconnect_task.add_done_callback(self._reconnect_task_done)
        return True

    def _reconnect_task_done(self, task):
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                log.warning("Remote port %s (%s) reconnect task failed: %s: %s",
                            self.port.get("id"), self.kind, type(exc).__name__, remote_error_detail(exc))
            if self.atv._reconnect_task is task:
                self._dead("Android TV reconnect task stopped")

    def _check_transport(self):
        protocol = self.atv._remote_message_protocol if self.atv else None
        task = self.atv._reconnect_task if self.atv else None
        if (protocol is None or protocol.transport is None or protocol.transport.is_closing()
                or protocol.on_con_lost.done() or (task is not None and task.done())):
            raise _ConnectionUnavailable("The Android TV connection is closed.")

    async def adb_connect(self, auth_timeout=60):
        await self._adb_remote.adb_connect(auth_timeout)

    @_pairing_action
    async def pair_start(self):
        if not self.atv:
            raise RemoteError("Set the device address first.")
        self.state, self.error = "pairing", ""
        try:
            await self._close()
            await self.atv.async_start_pairing()
        except Exception:
            self.state = "needs_pairing"
            self.error = "Could not start pairing. Try again."
            raise RemoteError(self.error) from None
        return {"prompt": "Type the 6-character code shown on the TV.", "code": True}

    @_pairing_action
    async def pair_finish(self, code):
        from androidtvremote2 import ConnectionClosed, InvalidAuth
        try:
            await self.atv.async_finish_pairing(code.strip())
        except InvalidAuth as e:
            self.state, self.error = "needs_pairing", "Wrong code. Start pairing again."
            raise RemoteError(self.error) from e
        except ConnectionClosed as e:
            self.state, self.error = "needs_pairing", "Pairing was cancelled on the TV. Start again."
            raise RemoteError(self.error) from e
        self.state = "starting"
        self._attempts = self._retry_at = 0
        self.poke()
        return {"done": True}

    async def key(self, key, direction="SHORT"):
        async def send():
            self.atv.send_key_command(key, direction)
            return "remote"

        try:
            return await self._send(send, replay=key not in ("POWER", "SLEEP", "WAKEUP"))
        except _ConnectionUnavailable as exc:
            if not self.adb_enabled:
                raise
            await self._adb_remote.adb_key(key, direction, replay=not exc.attempted)
            return "adb"

    async def text(self, text):
        async def send():
            # YouTube's keyboard ignores input-method text. Open its search results directly.
            if self.atv.current_app == YOUTUBE_ATV:
                self.atv.send_launch_app_command("vnd.youtube://results?search_query=" + quote(text))
                return "youtube"
            try:
                self.atv.send_text(text)
            except Exception as exc:
                if _command_timeout(exc) or _connection_error(exc):
                    raise
                raise _TypingUnavailable("Typing needs a text field selected on the TV.") from None
            return "remote"

        try:
            return await self._send(send)
        except (_ConnectionUnavailable, _TypingUnavailable):
            if not self.adb_enabled:
                raise
            return await self._adb_remote.text(text)

    async def launch(self, app_id):
        link, pkg = APPS[app_id]["androidtv"]

        async def send():
            self.atv.send_launch_app_command(link)
            return "remote"

        try:
            return await self._send(send)
        except _ConnectionUnavailable:
            if not self.adb_enabled:
                raise
            # Shield app shortcuts can use a different package from Fire TV.
            await self._adb_remote.adb_launch(pkg)
            return "adb"

    def info(self):
        adb = self._adb_remote
        d = {"adb_enabled": self.adb_enabled, "adb": adb.adb_state if self.adb_enabled else "off",
             "adb_error": adb.adb_error if self.adb_enabled else ""}
        if self.state == "connected" and self.atv:
            try:
                di = self.atv.device_info
                d.update(is_on=self.atv.is_on, current_app=self.atv.current_app)
                if isinstance(di, dict):
                    d["device"] = {k: di.get(k) for k in ("manufacturer", "model", "sw_version")}
            except Exception:
                pass
        return d


# ======================================================================================
class FireTVRemote(AdbMixin, BaseRemote):
    kind = "firetv"
    _adb_pairing_task = None
    pairing_help = ("On the Fire TV: Settings → My Fire TV → Developer options → turn on “ADB debugging”. "
                    "(No Developer options? Settings → My Fire TV → About → select the device name 7 times.) "
                    "Then press “Connect” here and choose “Allow” on the TV — tick “Always allow from this computer”.")

    async def start(self):
        if not self.host:
            self.state = "no_host"
        elif not (self.dir / "adb_ok").exists():
            self.state = "needs_pairing"
        await super().start()

    async def _close(self):
        if self._adb_pairing_task is not None:
            self._adb_pairing_task.cancel()
            await asyncio.gather(self._adb_pairing_task, return_exceptions=True)
        await self.adb_close()

    async def _connect(self):
        if not (self.dir / "adb_ok").exists():
            self._transition("needs_pairing", "ADB approval required")
            return False
        try:
            await self._open_adb(auth_timeout=6)
        except _AdbApprovalRequired as exc:
            (self.dir / "adb_ok").unlink(missing_ok=True)
            self.error = str(exc)
            self._transition("needs_pairing", "ADB approval required")
            return False
        return True

    def _connect_error(self, exc):
        self.adb_state = "error"
        self.adb_error = self.adb_error or super()._connect_error(exc)
        return self.adb_error

    def _check_transport(self):
        if self.adb is None or not self.adb.available:
            raise _ConnectionUnavailable("The ADB connection is closed.")

    async def _health_check(self):
        self._check_transport()
        result = await self.adb.shell("echo ok", timeout_s=2)
        if result.strip() != "ok":
            raise RemoteError("The ADB health check failed.")

    async def adb_connect(self, auth_timeout=60):
        async with self._connection_lock:
            if self._stopped:
                raise RemoteError("This remote was stopped.")
            if not self.host:
                raise RemoteError("Set the device address first.")
            if self._adb_pairing_task is not None:
                raise RemoteError("Pairing is in progress.")
            self.state, self.error = "pairing", ""
            task = self._adb_pairing_task = asyncio.create_task(self._pair_adb(auth_timeout))
        try:
            await task
            async with self._connection_lock:
                if self._stopped:
                    raise RemoteError("This remote was stopped.")
                self._connected()
                self.poke()
        except (Exception, asyncio.CancelledError) as exc:
            async with self._connection_lock:
                if not self._stopped:
                    self.state = "needs_pairing"
                    if isinstance(exc, RemoteError):
                        self.error = str(exc)
                    await self.adb_close()
            raise
        finally:
            self._adb_pairing_task = None

    async def _pair_adb(self, auth_timeout):
        try:
            await self.adb_close()
            await self._open_adb(auth_timeout)
        except Exception as exc:
            raise RemoteError(self._connect_error(exc)) from None

    async def pair_start(self):
        await self.adb_connect()
        return {"done": True}

    async def key(self, key, direction="SHORT"):
        await self.adb_key(key, direction)
        return "adb"

    async def text(self, text):
        await self.adb_text(text)
        return "adb"

    async def launch(self, app_id):
        await self.adb_launch(APPS[app_id]["firetv"])
        return "adb"


# ======================================================================================
class AppleTVRemote(BaseRemote):
    kind = "appletv"
    connect_timeout = 30
    health_interval = 45
    unsupported = {"VOLUME_MUTE", "SEARCH", "DEL", "ENTER", "CAPTIONS", "PROG_RED", "PROG_GREEN", "PROG_YELLOW", "PROG_BLUE", "INFO"}
    pairing_help = ("Press “Start pairing”: a 4-digit PIN appears on the Apple TV (you'll see it in the picture). Type it here. "
                    "Apple TV may ask twice (AirPlay, then Companion) — just enter each PIN.")

    def __init__(self, port, data_dir, store):
        super().__init__(port, data_dir, store)
        try:
            self.creds = json.loads(port.get("creds") or "{}")
        except ValueError:
            self.creds = {}
        self.atv = None
        self.conf = None
        self._pair_queue = []
        self._pairing = None
        self._listener = None
        self._session = None

    async def _scan(self):
        import pyatv
        loop = asyncio.get_running_loop()
        found = await pyatv.scan(loop, hosts=[self.host], timeout=5)
        if not found:
            raise RemoteError(f"No Apple TV answered at {self.host}.")
        conf = found[0]
        from pyatv.const import Protocol
        for name, proto in (("airplay", Protocol.AirPlay), ("companion", Protocol.Companion), ("mrp", Protocol.MRP)):
            if self.creds.get(name) and conf.get_service(proto):
                conf.set_credentials(proto, self.creds[name])
        self.conf = conf
        return conf

    def _needs(self, conf):
        """Protocols that still need pairing (in order)."""
        from pyatv.const import PairingRequirement, Protocol
        out = []
        for name, proto in (("airplay", Protocol.AirPlay), ("companion", Protocol.Companion)):
            svc = conf.get_service(proto)
            if svc and not self.creds.get(name) and svc.pairing != PairingRequirement.NotNeeded:
                out.append((name, proto))
        return out

    async def _close(self):
        atv, self.atv = self.atv, None
        self._listener = None
        self.conf = None
        self._pair_queue.clear()
        pairing, self._pairing = self._pairing, None
        session, self._session = self._session, None
        try:
            if atv is not None:
                tasks = atv.close()
                if tasks:
                    async with asyncio.timeout(2):
                        await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass
        finally:
            if session is not None:
                await session.close()
            if pairing is not None:
                try:
                    await pairing.close()
                except Exception:
                    pass

    async def _connect(self):
        import aiohttp
        import pyatv

        conf = await self._scan()
        if self._needs(conf):
            self.error = ""
            self._transition("needs_pairing", "pairing required")
            return False
        self._session = aiohttp.ClientSession()
        try:
            atv = await pyatv.connect(conf, asyncio.get_running_loop(), session=self._session)
        except pyatv.exceptions.AuthenticationError:
            await self._close()
            self.error = "The Apple TV no longer accepts TanchTV's pairing. Pair again."
            self._transition("needs_pairing", "pairing rejected")
            return False
        self.atv = atv
        remote = self

        class Listener:
            def connection_lost(self, exc):
                self.connection_closed()

            def connection_closed(self):
                if remote._listener is self:
                    remote._dead("Apple TV closed its connection")

        # pyatv holds a weak reference and delivers only the first notification per facade.
        self._listener = Listener()
        atv.listener = self._listener
        return True

    def _companion(self):
        from pyatv.const import Protocol

        power = self._proto(self.atv.power, Protocol.Companion)
        return power.api if power is not None else None

    def _check_transport(self):
        if self.atv is None:
            raise _ConnectionUnavailable("The Apple TV connection is closed.")
        companion = self._companion()
        mrp = self._mrp(self.atv.remote_control)
        if companion is not None:
            conn = companion._connection
            if conn is None or conn.transport is None or conn.transport.is_closing():
                raise _ConnectionUnavailable("The Apple TV Companion connection is closed.")
        if mrp is not None:
            conn = mrp.protocol.connection
            # Native MRP has a transport, while tunneled MRP uses the AirPlay data channel.
            if hasattr(conn, "data_channel"):
                transport = getattr(conn.data_channel, "transport", None)
            else:
                transport = conn._transport
            if transport is None or transport.is_closing():
                raise _ConnectionUnavailable("The Apple TV Media Remote connection is closed.")
        if companion is None and mrp is None:
            raise _ConnectionUnavailable("The Apple TV has no remote connection.")

    async def _health_check(self):
        self._check_transport()
        companion = self._companion()
        if companion is not None and self._power_state() is not False:
            await companion.app_list()
        # pyatv sends its own heartbeats on native MRP and AirPlay.

    @_pairing_action
    async def pair_start(self):
        import pyatv
        if not self.host:
            raise RemoteError("Set the device address first.")
        self.state, self.error = "pairing", ""
        await self._close()
        # Always pair from scratch: with old credentials attached the Apple TV treats us as already
        # paired and never shows a PIN (and an update/reset may have invalidated them anyway).
        self.creds = {}
        self.store({"creds": "{}"})
        conf = await self._scan()
        self._pair_queue = self._needs_all(conf)
        if not self._pair_queue:
            self.state = "starting"
            self._attempts = self._retry_at = 0
            self.poke()
            return {"done": True}
        return await self._begin_next(pyatv)

    def _needs_all(self, conf):
        from pyatv.const import Protocol
        return [(n, p) for n, p in (("airplay", Protocol.AirPlay), ("companion", Protocol.Companion)) if conf.get_service(p)]

    async def _begin_next(self, pyatv):
        name, proto = self._pair_queue[0]
        self._pairing = await pyatv.pair(self.conf, proto, asyncio.get_running_loop(), name="TanchTV")
        await self._pairing.begin()
        step = f" (step {len(self._needs_all(self.conf)) - len(self._pair_queue) + 1} of {len(self._needs_all(self.conf))})"
        return {"prompt": f"Type the PIN shown on the Apple TV{step}.", "code": True, "step": name}

    @_pairing_action
    async def pair_finish(self, code):
        import pyatv
        if not self._pairing:
            raise RemoteError("Start pairing first.")
        name, _ = self._pair_queue[0]
        self._pairing.pin(code.strip())
        try:
            await self._pairing.finish()
        except Exception as e:  # noqa: BLE001
            await self._close()
            self.state, self.error = "needs_pairing", "Wrong PIN or pairing cancelled. Start again."
            raise RemoteError("Wrong PIN or pairing cancelled. Start again.") from e
        if not self._pairing.has_paired:
            await self._close()
            self.state = "needs_pairing"
            raise RemoteError("Pairing didn't complete. Start again.")
        self.creds[name] = self._pairing.service.credentials
        self.store({"creds": json.dumps(self.creds)})
        await self._pairing.close()
        self._pairing = None
        self._pair_queue.pop(0)
        if self._pair_queue:
            return await self._begin_next(pyatv)
        self.state = "starting"
        self._attempts = self._retry_at = 0
        self.poke()
        return {"done": True}

    def _proto(self, iface, proto):
        try:
            return iface.get(proto)
        except Exception:  # noqa: BLE001
            return None

    def _mrp(self, iface):
        from pyatv.const import Protocol
        return self._proto(iface, Protocol.MRP)

    def _power_state(self):
        """True/False/None. The protocols disagree for a while after a change (Companion still says Off
        right after waking; MRP said Off while awake once), so: on if any says On, off if all say Off."""
        from pyatv.const import PowerState, Protocol
        states = []
        for proto in (Protocol.Companion, Protocol.MRP):
            pw = self._proto(self.atv.power, proto)
            try:
                if pw is not None and pw.power_state in (PowerState.On, PowerState.Off):
                    states.append(pw.power_state == PowerState.On)
            except Exception:  # noqa: BLE001
                pass
        if not states:
            return None
        return any(states)

    async def _power_sleep(self):
        """tvOS 26: Companion's HID Sleep works. Older tvOS (15) rejects it ('_hidC failed'); there,
        hold Home opens a panel with Sleep focused, so wait for it and press Select (over MRP)."""
        from pyatv.const import InputAction, Protocol
        pw = self._proto(self.atv.power, Protocol.Companion)
        if pw is not None:
            try:
                await pw.turn_off()
                return
            except Exception as e:  # noqa: BLE001
                if _command_timeout(e):
                    raise
                self._check_transport()
                if _connection_error(e):
                    raise
        rc = self._mrp(self.atv.remote_control)
        if rc is None:
            await self.atv.power.turn_off()
            return
        await rc.home(InputAction.Hold)
        await asyncio.sleep(1.5)
        await rc.select()

    async def _power_wake(self):
        """The wake command alone may leave HDMI off after a longer sleep (the box says On, the capture
        card still shows no signal). A button press always brings the picture back, and the first
        press on a sleeping Apple TV only wakes it, like the physical remote. So: wake, then Home."""
        from pyatv.const import Protocol
        for pw in (self._proto(self.atv.power, Protocol.Companion), self._mrp(self.atv.power), self.atv.power):
            if pw is None:
                continue
            try:
                await pw.turn_on()
                break
            except Exception as e:  # noqa: BLE001
                if _command_timeout(e):
                    raise
                self._check_transport()
                if _connection_error(e):
                    raise
        await asyncio.sleep(1)
        for rc in (self._proto(self.atv.remote_control, Protocol.Companion), self._mrp(self.atv.remote_control)):
            if rc is None:
                continue
            try:
                await rc.home()
                return
            except Exception as e:  # noqa: BLE001
                if _command_timeout(e):
                    raise
                self._check_transport()
                if _connection_error(e):
                    raise
        raise RemoteError("The Apple TV did not respond to Wake.")

    async def key(self, key, direction="SHORT"):
        from pyatv.const import InputAction

        if key in self.unsupported:
            raise RemoteError("Apple TV has no such button.")
        power = key in ("POWER", "SLEEP", "WAKEUP")

        async def send():
            rc = self.atv.remote_control
            mrp = self._mrp(rc)
            try:
                return await self._key(mrp or rc, key, direction, InputAction)
            except Exception as exc:
                if (power or key == "SETTINGS" or isinstance(exc, RemoteError) or mrp is None
                        or _command_timeout(exc) or _connection_error(exc)):
                    raise
                self._check_transport()
                return await self._key(rc, key, direction, InputAction)

        # A lost reply cannot tell us whether sleep/wake already happened, including a
        # disconnect caused by successful sleep. Only retry if preflight failed.
        return await self._send(send, replay=not power)

    async def _key(self, rc, key, direction, InputAction):
        if direction == "END_LONG":
            return "atv"
        hold = InputAction.Hold if direction == "START_LONG" else InputAction.SingleTap
        simple = {"DPAD_UP": rc.up, "DPAD_DOWN": rc.down, "DPAD_LEFT": rc.left, "DPAD_RIGHT": rc.right,
                  "MEDIA_PLAY_PAUSE": rc.play_pause, "MEDIA_NEXT": rc.next, "MEDIA_PREVIOUS": rc.previous,
                  "MEDIA_STOP": rc.stop, "MEDIA_FAST_FORWARD": rc.skip_forward, "MEDIA_REWIND": rc.skip_backward,
                  "VOLUME_UP": rc.volume_up, "VOLUME_DOWN": rc.volume_down, "CHANNEL_UP": rc.channel_up,
                  "CHANNEL_DOWN": rc.channel_down, "GUIDE": rc.guide, "MENU": rc.top_menu}
        if key in ("DPAD_CENTER",):
            await rc.select(action=hold)
        elif key == "BACK":
            await rc.menu(action=hold)
        elif key == "HOME":
            await (rc.home_hold() if direction == "START_LONG" else rc.home())
        elif key in ("POWER",):
            await (self._power_sleep() if self._power_state() is not False else self._power_wake())
        elif key == "WAKEUP":
            await self._power_wake()
        elif key == "SLEEP":
            await self._power_sleep()
        elif key == "SETTINGS":
            await self.atv.apps.launch_app("com.apple.TVSettings")
        elif key in simple:
            await simple[key]()
        else:
            raise RemoteError("Apple TV has no such button.")
        return "atv"

    async def text(self, text):
        async def send():
            try:
                await self.atv.keyboard.text_set(text)
            except Exception as exc:
                if _command_timeout(exc):
                    raise
                self._check_transport()
                if _connection_error(exc):
                    raise
                raise RemoteError("Select a text field on the Apple TV first.") from None
            return "atv"

        return await self._send(send)

    async def launch(self, app_id):
        async def send():
            await self.atv.apps.launch_app(APPS[app_id]["appletv"])
            return "atv"

        return await self._send(send)

    def info(self):
        d = {}
        if self.state == "connected" and self.atv:
            try:
                on = self._power_state()
                if on is not None:
                    d["is_on"] = on
            except Exception:  # noqa: BLE001
                pass
            try:
                d["device"] = {"manufacturer": "Apple", "model": str(self.atv.device_info.model_str), "sw_version": self.atv.device_info.version}
            except Exception:  # noqa: BLE001
                pass
        return d


DRIVERS = {"androidtv": AndroidTVRemote, "firetv": FireTVRemote, "appletv": AppleTVRemote}


# ======================================================================================
class Remotes:
    """One driver per port."""

    def __init__(self, data_root: Path, store):
        self.root = data_root
        self.store = store          # store(port_id, fields: dict)
        self.r: dict[int, BaseRemote] = {}

    async def add(self, port: dict):
        await self.remove(port["id"])
        cls = DRIVERS.get(port["kind"])
        if not cls:
            return
        drv = cls(port, self.root / str(port["id"]), lambda fields, pid=port["id"]: self.store(pid, fields))
        self.r[port["id"]] = drv
        try:
            await drv.start()
        except Exception as e:  # noqa: BLE001
            drv.state, drv.error = "error", f"Could not start the remote ({type(e).__name__})."

    async def remove(self, port_id: int):
        drv = self.r.pop(port_id, None)
        if drv:
            await drv.stop()

    def get(self, port_id: int) -> BaseRemote | None:
        return self.r.get(port_id)
