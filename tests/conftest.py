"""Shared test fixtures and offline fakes for TanchTV remote driver tests."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# Put ./app on sys.path so `import remotes` works without modifying app/.
APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from pyatv import exceptions as atv_errors  # noqa: E402
from pyatv.const import PairingRequirement, PowerState, Protocol  # noqa: E402
from pyatv.support.state_producer import StateProducer  # noqa: E402


class FakeClock:
    """Controllable monotonic + wall clock for testing backoff/timeouts without real waits."""

    def __init__(self, start_monotonic: float = 1000.0, start_wall: float = 1_700_000_000.0):
        self._mono = start_monotonic
        self._wall = start_wall

    def monotonic(self) -> float:
        return self._mono

    def time(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._mono += seconds
        self._wall += seconds


@pytest.fixture
def fake_clock(monkeypatch):
    import remotes

    clock = FakeClock()
    # Replace the module reference on `remotes` rather than mutating stdlib `time`,
    # so asyncio's event loop still sees the real monotonic clock for asyncio.sleep/wait_for.
    monkeypatch.setattr(
        remotes,
        "time",
        SimpleNamespace(monotonic=clock.monotonic, time=clock.time),
    )
    return clock


class FakeTransport:
    """Minimal asyncio.Transport double."""

    def __init__(self, closing: bool = False):
        self._closing = closing

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True


class FakeClientSession:
    """Minimal aiohttp.ClientSession double that tracks close()."""

    def __init__(self):
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class FakeCompanionAPI:
    def __init__(self, transport: FakeTransport | None = None):
        self._connection = SimpleNamespace(transport=transport or FakeTransport())
        self.app_list_calls = 0
        self.app_list_error: Exception | None = None

    async def app_list(self):
        self.app_list_calls += 1
        if self.app_list_error is not None:
            raise self.app_list_error
        return {"_c": {"com.apple.TVSettings": "Settings"}}


class FakeCompanionPower:
    def __init__(self, api: FakeCompanionAPI, power_state: PowerState = PowerState.On):
        self.api = api
        self.power_state = power_state
        self.turn_on_calls = 0
        self.turn_off_calls = 0
        self.turn_on_error: Exception | None = None
        self.turn_off_error: Exception | None = None

    async def turn_on(self):
        self.turn_on_calls += 1
        if self.turn_on_error is not None:
            raise self.turn_on_error

    async def turn_off(self):
        self.turn_off_calls += 1
        if self.turn_off_error is not None:
            raise self.turn_off_error


class FakeMrpPower:
    def __init__(self, power_state: PowerState = PowerState.On):
        self.power_state = power_state
        self.turn_on_calls = 0
        self.turn_off_calls = 0
        self.turn_on_error: Exception | None = None
        self.turn_off_error: Exception | None = None

    async def turn_on(self):
        self.turn_on_calls += 1
        if self.turn_on_error is not None:
            raise self.turn_on_error

    async def turn_off(self):
        self.turn_off_calls += 1
        if self.turn_off_error is not None:
            raise self.turn_off_error


class FakePowerFacade:
    def __init__(self, companion: FakeCompanionPower | None, mrp: FakeMrpPower | None):
        self._protos = {}
        if companion is not None:
            self._protos[Protocol.Companion] = companion
        if mrp is not None:
            self._protos[Protocol.MRP] = mrp
        self.turn_on_calls = 0
        self.turn_off_calls = 0

    def get(self, proto):
        return self._protos.get(proto)

    async def turn_on(self):
        self.turn_on_calls += 1

    async def turn_off(self):
        self.turn_off_calls += 1


class FakeMrpRemoteControl:
    """Mimics pyatv.protocols.mrp.MrpRemoteControl (including NotSupportedError on channel/guide)."""

    def __init__(self, transport: FakeTransport | None = None, *, tunneled: bool = True):
        t = transport or FakeTransport()
        if tunneled:
            conn = SimpleNamespace(data_channel=SimpleNamespace(transport=t))
        else:
            conn = SimpleNamespace(_transport=t)
        self.protocol = SimpleNamespace(connection=conn)
        self.calls: list[tuple[str, tuple, dict]] = []
        self.errors: dict[str, Exception] = {}

    async def _record(self, name: str, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            err = self.errors[name]
            raise err() if isinstance(err, type) else err

    async def up(self): await self._record("up")
    async def down(self): await self._record("down")
    async def left(self): await self._record("left")
    async def right(self): await self._record("right")
    async def select(self, action=None): await self._record("select", action=action)
    async def menu(self, action=None): await self._record("menu", action=action)
    async def home(self, action=None): await self._record("home", action)
    async def home_hold(self): await self._record("home_hold")
    async def top_menu(self): await self._record("top_menu")
    async def play_pause(self): await self._record("play_pause")
    async def next(self): await self._record("next")
    async def previous(self): await self._record("previous")
    async def stop(self): await self._record("stop")
    async def skip_forward(self): await self._record("skip_forward")
    async def skip_backward(self): await self._record("skip_backward")
    async def volume_up(self): await self._record("volume_up")
    async def volume_down(self): await self._record("volume_down")

    # Match real pyatv.interface.RemoteControl (not overridden on MrpRemoteControl):
    async def channel_up(self):
        self.calls.append(("channel_up", (), {}))
        raise atv_errors.NotSupportedError()

    async def channel_down(self):
        self.calls.append(("channel_down", (), {}))
        raise atv_errors.NotSupportedError()

    async def guide(self):
        self.calls.append(("guide", (), {}))
        raise atv_errors.NotSupportedError()


class FakeCompanionRemoteControl:
    def __init__(self):
        self.calls: list[tuple[str, tuple, dict]] = []
        self.errors: dict[str, Exception] = {}

    async def _record(self, name: str, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if name in self.errors:
            err = self.errors[name]
            raise err() if isinstance(err, type) else err

    async def up(self): await self._record("up")
    async def down(self): await self._record("down")
    async def left(self): await self._record("left")
    async def right(self): await self._record("right")
    async def select(self, action=None): await self._record("select", action=action)
    async def menu(self, action=None): await self._record("menu", action=action)
    async def home(self, action=None): await self._record("home", action)
    async def home_hold(self): await self._record("home_hold")
    async def top_menu(self): await self._record("top_menu")
    async def play_pause(self): await self._record("play_pause")
    async def next(self): await self._record("next")
    async def previous(self): await self._record("previous")
    async def stop(self): await self._record("stop")
    async def skip_forward(self): await self._record("skip_forward")
    async def skip_backward(self): await self._record("skip_backward")
    async def volume_up(self): await self._record("volume_up")
    async def volume_down(self): await self._record("volume_down")
    async def channel_up(self): await self._record("channel_up")
    async def channel_down(self): await self._record("channel_down")
    async def guide(self): await self._record("guide")


class FakeRemoteControlFacade:
    """Mimics pyatv FacadeRemoteControl relaying to Companion when MRP doesn't support a key."""

    def __init__(self, mrp: FakeMrpRemoteControl | None, companion: FakeCompanionRemoteControl | None):
        self._protos = {}
        if mrp is not None:
            self._protos[Protocol.MRP] = mrp
        if companion is not None:
            self._protos[Protocol.Companion] = companion
        self.fallback_calls: list[str] = []

    def get(self, proto):
        return self._protos.get(proto)

    def _target(self, name: str):
        comp = self._protos.get(Protocol.Companion)
        mrp = self._protos.get(Protocol.MRP)
        if name in ("channel_up", "channel_down", "guide") and comp is not None:
            return comp
        return comp or mrp

    def __getattr__(self, name: str):
        target = self._target(name)
        if target is None or not hasattr(target, name):
            raise AttributeError(name)

        async def _call(*args, **kwargs):
            self.fallback_calls.append(name)
            return await getattr(target, name)(*args, **kwargs)

        return _call


class FakeKeyboard:
    def __init__(self):
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def text_set(self, text: str):
        self.calls.append(text)
        if self.error is not None:
            raise self.error


class FakeApps:
    def __init__(self):
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def launch_app(self, app_id: str):
        self.calls.append(app_id)
        if self.error is not None:
            raise self.error


class FakePyAtvFacade(StateProducer):
    """Mimics pyatv.core.facade.FacadeAppleTV with real StateProducer(max_calls=1) weakref storage."""

    def __init__(
        self,
        *,
        power_state: PowerState = PowerState.On,
        mrp_power_state: PowerState | None = None,
        with_companion: bool = True,
        with_mrp: bool = True,
        tunneled_mrp: bool = True,
    ):
        super().__init__(max_calls=1)
        self.closed = False
        self.close_calls = 0
        self._blocked = False

        self.companion_transport = FakeTransport()
        self.mrp_transport = FakeTransport()

        self.companion_api = FakeCompanionAPI(self.companion_transport) if with_companion else None
        self.companion_power = FakeCompanionPower(self.companion_api, power_state) if with_companion else None
        self.mrp_power = FakeMrpPower(mrp_power_state if mrp_power_state is not None else power_state) if with_mrp else None
        self._power = FakePowerFacade(self.companion_power, self.mrp_power)

        self.mrp_rc = FakeMrpRemoteControl(self.mrp_transport, tunneled=tunneled_mrp) if with_mrp else None
        self.companion_rc = FakeCompanionRemoteControl() if with_companion else None
        self._remote_control = FakeRemoteControlFacade(self.mrp_rc, self.companion_rc)

        self._keyboard = FakeKeyboard()
        self._apps = FakeApps()
        self._device_info = SimpleNamespace(model_str="Apple TV 4K", version="26.0")

    def _guard(self, name: str):
        if self._blocked:
            raise atv_errors.BlockedStateError(f"{name} is blocked")

    @property
    def power(self):
        self._guard("power")
        return self._power

    @property
    def remote_control(self):
        self._guard("remote_control")
        return self._remote_control

    @property
    def keyboard(self):
        self._guard("keyboard")
        return self._keyboard

    @property
    def apps(self):
        self._guard("apps")
        return self._apps

    @property
    def device_info(self):
        self._guard("device_info")
        return self._device_info

    def state_was_updated(self) -> None:
        # Real FacadeAppleTV.state_was_updated() tears down and blocks everything.
        self.close()

    def close(self) -> set[asyncio.Task]:
        self.close_calls += 1
        if not self.closed:
            self.closed = True
            self._blocked = True
            self.companion_transport.close()
            self.mrp_transport.close()
        return set()

    def has_live_listener(self) -> bool:
        """Inspect StateProducer's private weakref to check if listener survived GC."""
        ref = getattr(self, "_StateProducer__listener", None)
        return ref is not None and ref() is not None

    def trigger_connection_lost(self, exc: Exception) -> None:
        self.listener.connection_lost(exc)

    def trigger_connection_closed(self) -> None:
        self.listener.connection_closed()


class FakePyAtvConfig:
    def __init__(self, *, pairing: PairingRequirement = PairingRequirement.Mandatory):
        self._services = {
            Protocol.AirPlay: SimpleNamespace(protocol=Protocol.AirPlay, pairing=pairing, credentials=None),
            Protocol.Companion: SimpleNamespace(protocol=Protocol.Companion, pairing=pairing, credentials=None),
        }

    def get_service(self, proto):
        return self._services.get(proto)

    def set_credentials(self, proto, creds):
        if proto in self._services:
            self._services[proto].credentials = creds


class FakeAndroidTVProtocol:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.transport: FakeTransport | None = FakeTransport()
        self.on_con_lost: asyncio.Future = loop.create_future()

    def close(self) -> None:
        if self.transport and not self.transport.is_closing():
            self.transport.close()


class FakeAndroidTVClient:
    """Offline double for androidtvremote2.AndroidTVRemote."""

    def __init__(self, name, certfile, keyfile, host):
        self.name = name
        self.certfile = certfile
        self.keyfile = keyfile
        self.host = host
        self._is_available_callbacks = []
        self._remote_message_protocol: FakeAndroidTVProtocol | None = None
        self._reconnect_task: asyncio.Task | None = None
        self.is_on = True
        self.current_app = ""
        self.device_info = {"manufacturer": "NVIDIA", "model": "SHIELD Android TV", "sw_version": "11"}

        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_error: Exception | None = None
        self.connect_hook = None
        self.key_calls: list[tuple[str, str]] = []
        self.key_errors: list[Exception | None] = []
        self.text_calls: list[str] = []
        self.launch_calls: list[str] = []
        self.pair_started = False
        self.pair_finished_code: str | None = None
        self._reconnect_blocker: asyncio.Event | None = None

    def add_is_available_updated_callback(self, cb):
        self._is_available_callbacks.append(cb)

    def emit_available(self, ok: bool):
        for cb in list(self._is_available_callbacks):
            cb(ok)

    async def async_generate_cert_if_missing(self):
        return False

    async def async_connect(self):
        self.connect_calls += 1
        if self.connect_hook is not None:
            await self.connect_hook(self)
        if self.connect_error is not None:
            raise self.connect_error
        loop = asyncio.get_running_loop()
        self._remote_message_protocol = FakeAndroidTVProtocol(loop)

    def keep_reconnecting(self, invalid_auth_callback=None):
        self._invalid_auth_cb = invalid_auth_callback
        self._reconnect_blocker = asyncio.Event()

        async def _wait():
            await self._reconnect_blocker.wait()

        self._reconnect_task = asyncio.create_task(_wait())

    def disconnect(self):
        self.disconnect_calls += 1
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        if self._remote_message_protocol is not None:
            self._remote_message_protocol.close()
            self._remote_message_protocol = None

    def send_key_command(self, key: str, direction: str = "SHORT"):
        self.key_calls.append((key, direction))
        if self.key_errors:
            err = self.key_errors.pop(0)
            if err is not None:
                raise err

    def send_text(self, text: str):
        self.text_calls.append(text)

    def send_launch_app_command(self, link: str):
        self.launch_calls.append(link)

    async def async_start_pairing(self):
        self.pair_started = True

    async def async_finish_pairing(self, code: str):
        self.pair_finished_code = code


class FakeAdbDevice:
    """Offline double for adb_shell.adb_device_async.AdbDeviceTcpAsync."""

    def __init__(self, host, port=5555, default_transport_timeout_s=9.0):
        self.host = host
        self.port = port
        self.available = False
        self.connect_calls = 0
        self.close_calls = 0
        self.shell_calls: list[str] = []
        self.connect_result: bool | Exception = True
        self.shell_handler = None

    async def connect(self, rsa_keys=None, auth_timeout_s=None, auth_callback=None):
        self.connect_calls += 1
        if isinstance(self.connect_result, Exception):
            raise self.connect_result
        self.available = bool(self.connect_result)
        return self.available

    async def close(self):
        self.close_calls += 1
        self.available = False

    async def shell(self, cmd: str, timeout_s=None):
        self.shell_calls.append(cmd)
        if self.shell_handler is not None:
            res = self.shell_handler(cmd)
            if asyncio.iscoroutine(res):
                return await res
            return res
        if cmd == "echo ok":
            return "ok\n"
        return ""
