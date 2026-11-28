"""Apple TV self-healing, weakref listener regression, half-open socket, health check, and sleep/wake tests."""

from __future__ import annotations

import asyncio
import gc
import json
from unittest.mock import AsyncMock

import aiohttp
import pyatv
import pytest
from pyatv import exceptions as atv_errors
from pyatv.const import PowerState

import remotes
from conftest import FakeClientSession, FakePyAtvConfig, FakePyAtvFacade


def _patch_pyatv(monkeypatch, facades: list[FakePyAtvFacade | Exception], *, conf=None):
    """Patch pyatv.scan, pyatv.connect, and aiohttp.ClientSession with offline doubles."""
    sessions: list[FakeClientSession] = []
    connect_calls = 0

    async def fake_scan(loop, hosts=None, timeout=5):
        return [conf or FakePyAtvConfig()]

    async def fake_connect(c, loop, session=None):
        nonlocal connect_calls
        connect_calls += 1
        item = facades.pop(0) if len(facades) > 1 else facades[0]
        if isinstance(item, Exception):
            raise item
        return item

    def fake_session():
        s = FakeClientSession()
        sessions.append(s)
        return s

    monkeypatch.setattr(pyatv, "scan", fake_scan)
    monkeypatch.setattr(pyatv, "connect", fake_connect)
    monkeypatch.setattr(aiohttp, "ClientSession", fake_session)
    return sessions, lambda: connect_calls


def _make_appletv(tmp_path, *, host="192.168.1.50", creds=None):
    if creds is None:
        creds = {"airplay": "ap_cred", "companion": "comp_cred"}
    stored = []
    port = {"id": 2, "kind": "appletv", "host": host, "creds": json.dumps(creds)}
    drv = remotes.AppleTVRemote(port, tmp_path / "port2", lambda fields: stored.append(fields))
    return drv, stored


# --------------------------------------------------------------------------------------
# (a) Root-cause regression: listener weakref survives gc.collect() + dropped socket recovery
# --------------------------------------------------------------------------------------
async def test_appletv_listener_survives_gc_regression(monkeypatch, tmp_path):
    """ROOT-CAUSE REGRESSION TEST: pyatv stores facade.listener as a weakref.

    On main (`atv.listener = _L()`), the listener temporary is collected on gc.collect(),
    so connection_lost/closed silently becomes a no-op and state stays 'connected' forever.
    On fix/remote-self-heal, the driver holds a strong reference (`self._listener`).
    """
    facade = FakePyAtvFacade()
    _patch_pyatv(monkeypatch, [facade])
    drv, _ = _make_appletv(tmp_path)

    # Connect via _reconnect directly so we don't race the background loop.
    await drv._reconnect()
    assert drv.state == "connected"

    # Force garbage collection — a weakref-only temporary listener would die right here.
    gc.collect()
    assert facade.has_live_listener(), "pyatv facade listener was garbage-collected!"

    facade.trigger_connection_lost(OSError("connection reset by peer"))
    assert drv.state != "connected"
    assert drv.state == "reconnecting"

    await drv.stop()


async def test_appletv_dropped_socket_reconnects_with_backoff_and_next_key_works(
    monkeypatch, tmp_path, fake_clock
):
    """(a) connection_lost -> leaves connected -> supervisor reconnects with backoff -> next key works."""
    f1 = FakePyAtvFacade()
    f2 = FakePyAtvFacade()
    sessions, get_connects = _patch_pyatv(
        monkeypatch, [f1, atv_errors.ConnectionFailedError("temporarily down"), f2]
    )
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.0)

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout):
        # Advance our fake clock when the supervisor sleeps for backoff.
        if timeout and timeout > 0:
            fake_clock.advance(timeout)
        return await orig_wait_for(aw, timeout=0.005)

    monkeypatch.setattr(remotes.asyncio, "wait_for", fast_wait_for)

    drv, _ = _make_appletv(tmp_path)
    await drv.start()
    try:
        # Wait for initial connection.
        for _ in range(40):
            if drv.state == "connected":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        assert drv.atv is f1

        # Simulate dropped socket on f1.
        f1.trigger_connection_lost(OSError("socket dropped"))
        assert drv.state == "reconnecting"

        # Wait for supervisor to fail once (unreachable + backoff) and succeed on f2.
        for _ in range(80):
            if drv.state == "connected" and drv.atv is f2:
                break
            await asyncio.sleep(0.005)

        assert drv.state == "connected"
        assert drv.atv is f2
        assert drv.reconnects == 1
        assert get_connects() == 3
        # Old facade and old aiohttp session must be closed (no leak).
        assert f1.closed
        assert sessions[0].closed

        # Next key works on the new facade.
        via = await drv.key("DPAD_UP")
        assert via == "atv"
        assert len(f2.mrp_rc.calls) == 1
        assert f2.mrp_rc.calls[0][0] == "up"
    finally:
        await drv.stop()


# --------------------------------------------------------------------------------------
# (b) Silent half-open socket: retry-once semantics, never double-sent on success
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "exc",
    [
        OSError("broken pipe"),
        atv_errors.InvalidStateError("not connected"),
        RuntimeError(""),
        RuntimeError("socket.send() raised exception"),
    ],
)
async def test_appletv_silent_half_open_reconnects_and_retries_once(monkeypatch, tmp_path, exc):
    """(b) No listener callback fires, send raises transport error -> reconnect + retry key once."""
    f1 = FakePyAtvFacade()
    f1.mrp_rc.errors["up"] = exc
    f2 = FakePyAtvFacade()
    sessions, get_connects = _patch_pyatv(monkeypatch, [f1, f2])

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert drv.state == "connected"

    via = await drv.key("DPAD_UP")
    assert via == "atv"
    assert drv.state == "connected"
    assert drv.atv is f2
    assert drv.reconnects == 1
    assert get_connects() == 2
    assert len(f1.mrp_rc.calls) == 1  # failed attempt on dead socket
    assert len(f2.mrp_rc.calls) == 1  # retried exactly once on new socket
    assert f1.closed and sessions[0].closed

    # Subsequent healthy key is sent exactly once (never twice).
    await drv.key("DPAD_DOWN")
    assert [c[0] for c in f2.mrp_rc.calls] == ["up", "down"]
    await drv.stop()


async def test_appletv_retry_failure_raises_clean_error_without_third_attempt(monkeypatch, tmp_path):
    """(b) If the single retry on the new connection ALSO fails, raise RemoteError cleanly."""
    f1 = FakePyAtvFacade()
    f1.mrp_rc.errors["up"] = OSError("dead 1")
    f2 = FakePyAtvFacade()
    f2.mrp_rc.errors["up"] = OSError("dead 2")
    _patch_pyatv(monkeypatch, [f1, f2])

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()

    with pytest.raises(remotes.RemoteError, match="lost during the command"):
        await drv.key("DPAD_UP")

    assert len(f1.mrp_rc.calls) == 1
    assert len(f2.mrp_rc.calls) == 1
    assert drv.state == "reconnecting"
    await drv.stop()


# --------------------------------------------------------------------------------------
# (e) Periodic health check detects dead connection with no key press and no callback
# --------------------------------------------------------------------------------------
async def test_appletv_periodic_health_check_detects_silent_dead_connection(monkeypatch, tmp_path):
    """(e) No key press, no listener callback -> 2 health check failures trigger reconnect."""
    f1 = FakePyAtvFacade()
    f2 = FakePyAtvFacade()
    _patch_pyatv(monkeypatch, [f1, f2])

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout):
        return await orig_wait_for(aw, timeout=min(timeout, 0.005))

    monkeypatch.setattr(remotes.asyncio, "wait_for", fast_wait_for)

    drv, _ = _make_appletv(tmp_path)
    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected" and f1.companion_api.app_list_calls >= 1:
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        assert drv.last_ok is not None

        # Silently break Companion app_list without firing any listener callback.
        f1.companion_api.app_list_error = atv_errors.OperationTimeoutError("timed out")

        for _ in range(80):
            if drv.atv is f2 and drv.state == "connected":
                break
            await asyncio.sleep(0.005)

        assert drv.atv is f2
        assert drv.state == "connected"
        assert drv.reconnects == 1
        assert f1.companion_api.app_list_calls >= 2
    finally:
        await drv.stop()


# --------------------------------------------------------------------------------------
# (f) Apple TV sleep/wake + _hidC failed on older tvOS
# --------------------------------------------------------------------------------------
async def test_appletv_sleep_disconnect_then_power_and_home_wake_once(monkeypatch, tmp_path):
    """(f) Companion closes cleanly on sleep -> user presses POWER -> reconnects, wakes once, never flips twice."""
    f1 = FakePyAtvFacade(power_state=PowerState.On)
    f2 = FakePyAtvFacade(power_state=PowerState.Off)
    _patch_pyatv(monkeypatch, [f1, f2])

    # Avoid real 1s sleep inside _power_wake.
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(remotes.asyncio, "sleep", lambda _s: orig_sleep(0))

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert drv.state == "connected"

    # Apple TV goes to sleep and closes Companion cleanly (connection_closed, no exc).
    f1.trigger_connection_closed()
    assert drv.state == "reconnecting"

    # User presses POWER -> lazy reconnect happens inside _send, wake path runs once.
    via = await drv.key("POWER")
    assert via == "atv"
    assert drv.atv is f2
    assert drv.state == "connected"
    assert f2.companion_power.turn_on_calls == 1
    assert f2.companion_power.turn_off_calls == 0
    assert [c[0] for c in f2.companion_rc.calls] == ["home"]

    # If POWER fails mid-send (e.g. Apple TV disconnects during sleep), it must NOT replay/flip twice!
    f2.companion_power.power_state = PowerState.On
    f2.mrp_power.power_state = PowerState.On
    f2.companion_power.turn_off_error = OSError("peer closed during sleep")

    with pytest.raises(remotes.RemoteError, match="lost during the command"):
        await drv.key("POWER")

    assert f2.companion_power.turn_off_calls == 1  # sent ONCE, never replayed!
    await drv.stop()


async def test_appletv_sleep_disconnect_then_home_reconnects(monkeypatch, tmp_path):
    """(f) After sleep disconnect, pressing HOME lazily reconnects and delivers home once."""
    f1 = FakePyAtvFacade(power_state=PowerState.On)
    f2 = FakePyAtvFacade(power_state=PowerState.Off)
    _patch_pyatv(monkeypatch, [f1, f2])

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    f1.trigger_connection_closed()
    assert drv.state == "reconnecting"

    via = await drv.key("HOME")
    assert via == "atv"
    assert drv.atv is f2
    assert [c[0] for c in f2.mrp_rc.calls] == ["home"]
    await drv.stop()


async def test_appletv_hidc_failed_uses_home_hold_fallback_without_disconnect(monkeypatch, tmp_path):
    """(f) Older tvOS rejects HID Sleep with '_hidC failed' -> Home-hold + Select fallback, NOT dead connection."""
    f1 = FakePyAtvFacade(power_state=PowerState.On)
    f1.companion_power.turn_off_error = atv_errors.ProtocolError("Command _hidC failed")
    _, get_connects = _patch_pyatv(monkeypatch, [f1])

    orig_sleep = asyncio.sleep
    monkeypatch.setattr(remotes.asyncio, "sleep", lambda _s: orig_sleep(0))

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert get_connects() == 1

    via = await drv.key("SLEEP")
    assert via == "atv"
    assert drv.state == "connected"
    assert drv.reconnects == 0
    assert get_connects() == 1  # did NOT reconnect!
    assert [c[0] for c in f1.mrp_rc.calls] == ["home", "select"]
    await drv.stop()


# --------------------------------------------------------------------------------------
# Real bugs uncovered during independent code review (kept intentionally failing!)
# --------------------------------------------------------------------------------------
async def test_BUG_appletv_channel_up_mrp_not_supported_should_fallback_to_companion(
    monkeypatch, tmp_path
):
    """BUG (BLOCKER): _connection_error() matches empty-message NotSupportedError() from MrpRemoteControl.

    In pyatv 0.18.0, MrpRemoteControl inherits RemoteControl.channel_up/channel_down/guide,
    which raise `pyatv.exceptions.NotSupportedError()` with an empty message `""`.
    AppleTVRemote.key() intends to catch that and fall back to Companion (`self._key(rc, ...)`),
    but `_connection_error()` returns True on `not message`, killing the healthy connection twice
    and failing the key!
    """
    f1 = FakePyAtvFacade()
    f2 = FakePyAtvFacade()
    _, get_connects = _patch_pyatv(monkeypatch, [f1, f2])

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert get_connects() == 1

    via = await drv.key("CHANNEL_UP")
    assert via == "atv"
    assert drv.state == "connected"
    assert get_connects() == 1, "Healthy connection should NOT be torn down on NotSupportedError()"
    assert [c[0] for c in f1.companion_rc.calls] == ["channel_up"]
    await drv.stop()


async def test_BUG_appletv_companion_command_rejection_should_not_kill_connection(
    monkeypatch, tmp_path
):
    """BUG (SHOULD-FIX): _connection_error() treats bare Companion ProtocolError rejections as dead connections.

    In pyatv 0.18.0 (`companion/protocol.py:174`), server-side OPACK `_em` rejections raise
    `ProtocolError("Command failed: <reason>")` with `__cause__ is None` (whereas transport
    errors in `companion/api.py:184` always chain `from ex`). Launching an uninstalled app
    should NOT disconnect and reconnect a healthy Apple TV session.
    """
    f1 = FakePyAtvFacade()
    f1.apps.error = atv_errors.ProtocolError("Command failed: Application not found")
    f2 = FakePyAtvFacade()
    f2.apps.error = atv_errors.ProtocolError("Command failed: Application not found")
    _, get_connects = _patch_pyatv(monkeypatch, [f1, f2])

    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert get_connects() == 1

    try:
        with pytest.raises(atv_errors.ProtocolError):
            await drv.launch("netflix")
    finally:
        await drv.stop()

    assert get_connects() == 1, "App rejection should NOT tear down and reconnect a healthy session"
    assert drv.reconnects == 0


async def test_appletv_standby_health_check_only_checks_transport(monkeypatch, tmp_path):
    facade = FakePyAtvFacade(power_state=PowerState.Off)
    _patch_pyatv(monkeypatch, [facade])
    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()
    assert drv.health_interval >= 45

    await drv._health_check()
    assert facade.companion_api.app_list_calls == 0
    drv.atv = None
    with pytest.raises(remotes._ConnectionUnavailable):
        await drv._health_check()
    drv.atv = facade
    await drv.stop()



@pytest.mark.parametrize("error", [TimeoutError, atv_errors.OperationTimeoutError])
async def test_appletv_command_timeout_is_not_replayed(monkeypatch, tmp_path, error):
    f1 = FakePyAtvFacade()
    f1.mrp_rc.errors["up"] = error("no response")
    f2 = FakePyAtvFacade()
    _, get_connects = _patch_pyatv(monkeypatch, [f1, f2])
    drv, _ = _make_appletv(tmp_path)
    await drv._reconnect()

    with pytest.raises(remotes.RemoteError, match="^The command timed out; try again$"):
        await drv.key("DPAD_UP")
    assert drv.state == "reconnecting"
    assert len(f1.mrp_rc.calls) == 1
    await drv._reconnect()
    assert drv.state == "connected"
    assert get_connects() == 2
    assert f1.closed
    assert f2.mrp_rc.calls == []
    await drv.stop()
