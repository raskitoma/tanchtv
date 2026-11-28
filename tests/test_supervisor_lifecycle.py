"""Supervisor lifecycle tests: backoff/retry exhaustion, concurrent locking, status(), stop(), and pairing."""

from __future__ import annotations

import asyncio
import json
import warnings

import aiohttp
import pyatv
import pytest
from pyatv import exceptions as atv_errors
from pyatv.const import PairingRequirement

import remotes
from conftest import FakeClientSession, FakePyAtvConfig, FakePyAtvFacade


class StubRemote(remotes.BaseRemote):
    """Deterministic BaseRemote subclass for unit-testing shared supervisor semantics."""

    kind = "stub"
    unsupported = {"INFO"}
    pairing_help = "Pair me."

    def __init__(self, port, data_dir, store):
        super().__init__(port, data_dir, store)
        self.connect_calls = 0
        self.close_calls = 0
        self.health_calls = 0
        self.send_calls = 0
        self.connect_behavior = None  # callable returning bool or raising
        self.health_behavior = None
        self.send_behavior = None
        self.transport_ok = True

    async def _connect(self):
        self.connect_calls += 1
        if self.connect_behavior is not None:
            res = self.connect_behavior(self.connect_calls)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        self.transport_ok = True
        return True

    async def _close(self):
        self.close_calls += 1

    def _check_transport(self):
        if not self.transport_ok:
            raise remotes._ConnectionUnavailable("stub transport closed")

    async def _health_check(self):
        self.health_calls += 1
        self._check_transport()
        if self.health_behavior is not None:
            res = self.health_behavior(self.health_calls)
            if asyncio.iscoroutine(res):
                await res

    async def key(self, key: str, direction: str = "SHORT") -> str:
        async def send():
            self.send_calls += 1
            if self.send_behavior is not None:
                res = self.send_behavior(self.send_calls, key)
                if asyncio.iscoroutine(res):
                    return await res
                return res
            return "stub"

        return await self._send(send, replay=key not in ("POWER", "SLEEP", "WAKEUP"))


def _make_stub(tmp_path, host="10.0.0.5"):
    return StubRemote({"id": 7, "kind": "stub", "host": host}, tmp_path / "port7", lambda _: None)


# --------------------------------------------------------------------------------------
# (c) Retry exhaustion, clean RemoteError, exponential backoff cap + reset on success
# --------------------------------------------------------------------------------------
async def test_retry_exhaustion_and_exponential_backoff_cap_and_reset(monkeypatch, tmp_path, fake_clock):
    """(c) Failed reconnects grow backoff 1->2->4->8->16->30, cap at 30s, return clean RemoteError, reset after a stable connection."""
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.0)
    drv = _make_stub(tmp_path)
    drv.connect_behavior = lambda n: (_ for _ in ()).throw(OSError("network unreachable"))

    # First key triggers reconnect attempt 1 -> fails -> state unreachable, clean RemoteError.
    with pytest.raises(remotes.RemoteError) as excinfo:
        await drv.key("DPAD_UP")
    assert "reachable" in str(excinfo.value).lower()
    assert "network unreachable" not in str(excinfo.value).lower()
    assert drv.state == "unreachable"
    assert drv._attempts == 1
    assert drv._retry_at - fake_clock.monotonic() == pytest.approx(1.0)

    # Calling key() immediately before retry_at does NOT hot-loop reconnects.
    with pytest.raises(remotes.RemoteError):
        await drv.key("DPAD_UP")
    assert drv.connect_calls == 1

    expected_delays = [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    for expected in expected_delays:
        fake_clock.advance(drv._retry_at - fake_clock.monotonic() + 0.001)
        await drv._reconnect()
        assert drv.state == "unreachable"
        assert drv._retry_at - fake_clock.monotonic() == pytest.approx(expected)

    # Recovery clears the pending retry while preserving the backoff history.
    drv.connect_behavior = lambda n: True
    fake_clock.advance(31.0)
    await drv._reconnect()
    assert drv.state == "connected"
    assert drv._attempts == 8
    assert drv._retry_at == 0
    assert drv.error == ""
    fake_clock.advance(59)
    drv._reset_backoff_if_stable()
    assert drv._attempts == 8
    fake_clock.advance(1)
    drv._dead("dropped after a stable connection")
    assert drv._attempts == 0
    await drv._reconnect()
    assert drv.state == "connected"
    await drv.stop()


# --------------------------------------------------------------------------------------
# (d) Concurrent key presses while dead: only ONE reconnect happens, all get results
# --------------------------------------------------------------------------------------
async def test_concurrent_key_presses_while_dead_trigger_single_reconnect(tmp_path):
    """(d) 5 concurrent key presses while dead serialize on _connection_lock -> 1 reconnect, all 5 succeed."""
    drv = _make_stub(tmp_path)
    await drv._reconnect()
    assert drv.state == "connected"

    # Drop connection without supervisor running.
    drv._dead("dropped")
    assert drv.state == "reconnecting"

    connect_started = asyncio.Event()
    allow_connect = asyncio.Event()

    async def slow_connect(n):
        connect_started.set()
        await allow_connect.wait()
        drv.transport_ok = True
        return True

    drv.connect_behavior = slow_connect
    prev_connects = drv.connect_calls

    tasks = [asyncio.create_task(drv.key("DPAD_UP")) for _ in range(5)]
    await connect_started.wait()
    # Give the other 4 tasks a chance to queue on _connection_lock.
    await asyncio.sleep(0.01)
    allow_connect.set()

    results = await asyncio.gather(*tasks)
    assert results == ["stub"] * 5
    assert drv.connect_calls - prev_connects == 1
    assert drv.send_calls == 5
    assert drv.reconnects == 1
    await drv.stop()


async def test_concurrent_key_presses_while_dead_when_reconnect_fails(monkeypatch, tmp_path, fake_clock):
    """(d) 5 concurrent presses when reconnect fails -> only 1 connect attempt, all 5 get RemoteError."""
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.0)
    drv = _make_stub(tmp_path)
    await drv._reconnect()
    drv._dead("dropped")

    async def failing_connect(n):
        await asyncio.sleep(0.01)
        raise OSError("refused")

    drv.connect_behavior = failing_connect
    prev_connects = drv.connect_calls

    results = await asyncio.gather(*(drv.key("DPAD_UP") for _ in range(5)), return_exceptions=True)
    assert all(isinstance(r, remotes.RemoteError) for r in results)
    assert drv.connect_calls - prev_connects == 1
    await drv.stop()


# --------------------------------------------------------------------------------------
# (h) status(): admin vs non-admin payload shape
# --------------------------------------------------------------------------------------
async def test_status_payload_admin_vs_non_admin(monkeypatch, tmp_path, fake_clock):
    """(h) Non-admin stays minimal; admin gets last_ok/reconnects/retry_in/etc.; reconnecting exposed."""
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.0)
    drv = _make_stub(tmp_path)

    # Initial starting state
    non_admin = drv.status(admin=False)
    assert non_admin == {"remote": "starting"}
    for forbidden in ("last_ok", "reconnects", "retry_in", "host", "remote_error", "kind", "unsupported"):
        assert forbidden not in non_admin

    # Connected + command updates last_ok
    await drv._reconnect()
    await drv.key("DPAD_UP")
    admin_ok = drv.status(admin=True)
    assert drv.status(admin=False) == {"remote": "connected"}
    assert admin_ok["remote"] == "connected"
    assert admin_ok["kind"] == "stub"
    assert admin_ok["host"] == "10.0.0.5"
    assert admin_ok["unsupported"] == ["INFO"]
    assert admin_ok["last_ok"] == fake_clock.time()
    assert admin_ok["reconnects"] == 0
    assert admin_ok["retry_in"] == 0

    # Reconnecting state exposed to both
    drv._dead("lost")
    assert drv.status(admin=False) == {"remote": "reconnecting"}
    assert drv.status(admin=True)["remote"] == "reconnecting"

    # Unreachable state exposes positive retry_in only to admin
    drv.connect_behavior = lambda n: (_ for _ in ()).throw(OSError("down"))
    await drv._reconnect()
    assert drv.status(admin=False) == {"remote": "unreachable"}
    admin_unreach = drv.status(admin=True)
    assert admin_unreach["remote"] == "unreachable"
    assert admin_unreach["retry_in"] == pytest.approx(1.0)
    assert "OSError" in admin_unreach["remote_error"]

    # After recovery, reconnects == 1 and retry_in == 0
    drv.connect_behavior = lambda n: True
    fake_clock.advance(2.0)
    await drv._reconnect()
    admin_recovered = drv.status(admin=True)
    assert admin_recovered["reconnects"] == 1
    assert admin_recovered["retry_in"] == 0
    await drv.stop()


# --------------------------------------------------------------------------------------
# (i) stop() cancels supervisor cleanly + pairing states not disturbed by supervisor
# --------------------------------------------------------------------------------------
async def test_stop_cancels_supervisors_cleanly_no_pending_tasks(monkeypatch, tmp_path):
    """(i) stop() cleanly cancels and awaits supervisor tasks with zero pending-task warnings."""
    facade = FakePyAtvFacade()
    sessions = []
    monkeypatch.setattr(pyatv, "scan", lambda loop, hosts=None, timeout=5: asyncio.sleep(0, [FakePyAtvConfig()]))
    monkeypatch.setattr(pyatv, "connect", lambda c, loop, session=None: asyncio.sleep(0, facade))
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: sessions.append(FakeClientSession()) or sessions[-1])

    atv = remotes.AppleTVRemote(
        {"id": 1, "kind": "appletv", "host": "10.0.0.1", "creds": json.dumps({"airplay": "a", "companion": "c"})},
        tmp_path / "atv",
        lambda _: None,
    )
    ftv = remotes.FireTVRemote({"id": 2, "kind": "firetv", "host": "10.0.0.2"}, tmp_path / "ftv", lambda _: None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await atv.start()
        await ftv.start()
        await asyncio.sleep(0.01)
        await atv.stop()
        await ftv.stop()

    assert atv._task.done()
    assert ftv._task.done()
    assert sessions and sessions[0].closed
    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert not runtime_warnings, f"Unexpected runtime warnings: {runtime_warnings}"


@pytest.mark.parametrize("state", ["needs_pairing", "pairing", "no_host"])
async def test_supervisor_does_not_disturb_pairing_or_no_host_states(monkeypatch, tmp_path, state):
    """(i) Supervisor _loop() must never connect or mutate state while in needs_pairing/pairing/no_host."""
    orig_wait_for = asyncio.wait_for
    ticks = 0

    async def fast_wait_for(aw, timeout):
        nonlocal ticks
        ticks += 1
        return await orig_wait_for(aw, timeout=0.005)

    monkeypatch.setattr(remotes.asyncio, "wait_for", fast_wait_for)

    host = "" if state == "no_host" else "10.0.0.9"
    drv = _make_stub(tmp_path, host=host)
    drv.state = state

    await drv.start()
    try:
        for _ in range(30):
            if ticks >= 3:
                break
            await asyncio.sleep(0.005)
        assert ticks >= 3
        assert drv.state == state
        assert drv.connect_calls == 0
        assert drv.health_calls == 0
    finally:
        await drv.stop()


async def test_appletv_pairing_flow_untouched_by_supervisor(monkeypatch, tmp_path):
    """(i) Apple TV pair_start -> pair_finish completes cleanly while supervisor is running."""
    conf = FakePyAtvConfig(pairing=PairingRequirement.Mandatory)

    class FakePairingHandler:
        def __init__(self, proto):
            self.service = type("Svc", (), {"credentials": f"cred_{proto.name.lower()}"})()
            self.has_paired = True
            self.pins = []
            self.closed = False

        async def begin(self):
            pass

        def pin(self, code):
            self.pins.append(code)

        async def finish(self):
            pass

        async def close(self):
            self.closed = True

    handlers = []

    async def fake_scan(loop, hosts=None, timeout=5):
        return [conf]

    async def fake_pair(c, proto, loop, name=None):
        h = FakePairingHandler(proto)
        handlers.append(h)
        return h

    facade = FakePyAtvFacade()
    monkeypatch.setattr(pyatv, "scan", fake_scan)
    monkeypatch.setattr(pyatv, "pair", fake_pair)
    monkeypatch.setattr(pyatv, "connect", lambda c, loop, session=None: asyncio.sleep(0, facade))
    monkeypatch.setattr(aiohttp, "ClientSession", FakeClientSession)

    stored = []
    drv = remotes.AppleTVRemote(
        {"id": 3, "kind": "appletv", "host": "10.0.0.3", "creds": "{}"},
        tmp_path / "atv_pair",
        lambda fields: stored.append(fields),
    )
    await drv.start()
    try:
        for _ in range(30):
            if drv.state == "needs_pairing":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "needs_pairing"

        res1 = await drv.pair_start()
        assert res1["step"] == "airplay"
        assert drv.state == "pairing"

        # Poking supervisor while pairing must NOT disturb pairing state.
        drv.poke()
        await asyncio.sleep(0.01)
        assert drv.state == "pairing"

        res2 = await drv.pair_finish("1234")
        assert res2["step"] == "companion"
        assert drv.state == "pairing"

        res3 = await drv.pair_finish("5678")
        assert res3 == {"done": True}

        for _ in range(40):
            if drv.state == "connected":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        assert drv.creds == {"airplay": "cred_airplay", "companion": "cred_companion"}
    finally:
        await drv.stop()


# --------------------------------------------------------------------------------------
# Real bug uncovered during independent code review (kept intentionally failing!)
# --------------------------------------------------------------------------------------
async def test_BUG_send_does_not_retry_after_stop(tmp_path):
    """BUG (SHOULD-FIX): If stop() runs while _send() is mid-flight and command() fails with OSError,
    _dead() returns early because `_stopped` is True, leaving `state == 'connected'`.
    `require_connected()` then passes and `_send()` executes command() a SECOND time on a stopped remote!
    """
    drv = _make_stub(tmp_path)
    await drv._reconnect()
    assert drv.state == "connected"

    entered = asyncio.Event()
    release = asyncio.Event()

    async def failing_send(call_num, key):
        if call_num == 1:
            entered.set()
            await release.wait()
            raise OSError("socket closed during shutdown")
        return "stub"

    drv.send_behavior = failing_send

    send_task = asyncio.create_task(drv.key("DPAD_UP"))
    await entered.wait()

    stop_task = asyncio.create_task(drv.stop())
    await asyncio.sleep(0.005)  # stop() has set _stopped=True and is waiting on _connection_lock
    release.set()

    try:
        await send_task
    except remotes.RemoteError:
        pass
    await stop_task

    assert drv.send_calls == 1, f"Expected 1 send call before stop, got {drv.send_calls} (retried after stop!)"


async def test_key_can_bypass_capped_background_backoff(monkeypatch, tmp_path, fake_clock):
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.25)
    drv = _make_stub(tmp_path)

    def offline(_):
        raise OSError("offline")

    drv.connect_behavior = offline
    for _ in range(6):
        await drv._reconnect()
        if drv.connect_calls < 6:
            fake_clock.advance(drv._retry_at - fake_clock.monotonic())
    assert drv._retry_at - fake_clock.monotonic() == pytest.approx(30.25)

    drv.connect_behavior = lambda _: True
    fake_clock.advance(1.9)
    with pytest.raises(remotes.RemoteError):
        await drv.key("HOME")
    assert drv.connect_calls == 6

    fake_clock.advance(0.2)
    await drv._reconnect()
    assert drv.connect_calls == 6
    assert await drv.key("HOME") == "stub"
    assert drv.connect_calls == 7


async def test_short_lived_connections_increase_backoff(monkeypatch, tmp_path, fake_clock):
    monkeypatch.setattr(remotes.random, "uniform", lambda a, b: 0.0)
    drv = _make_stub(tmp_path)
    await drv._reconnect()
    drv._dead("first drop")
    await drv._reconnect()
    assert drv.connect_calls == 2

    for delay in (1, 2, 4):
        drv._dead("dropped again")
        assert drv.status(admin=True)["retry_in"] == delay
        connects = drv.connect_calls
        await drv._reconnect()
        await drv._reconnect(force=True)
        assert drv.connect_calls == connects
        fake_clock.advance(delay)
        await drv._reconnect()
        assert drv.state == "connected"
        assert drv.connect_calls == connects + 1
    await drv.stop()
