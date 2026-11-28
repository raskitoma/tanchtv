"""Android TV / NVIDIA Shield (androidtvremote2) and Fire TV / ADB self-healing tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import androidtvremote2
import pytest
from adb_shell import adb_device_async
from adb_shell.auth import keygen as adb_keygen
from adb_shell.auth import sign_pythonrsa

import remotes
from conftest import FakeAdbDevice, FakeAndroidTVClient


def _patch_androidtv(monkeypatch, clients_out: list[FakeAndroidTVClient]):
    def factory(name, certfile, keyfile, host):
        c = FakeAndroidTVClient(name, certfile, keyfile, host)
        clients_out.append(c)
        return c

    monkeypatch.setattr(androidtvremote2, "AndroidTVRemote", factory)


def _patch_adb(monkeypatch, devices_out: list[FakeAdbDevice], *, connect_result=True, shell_handler=None):
    def fake_keygen(path):
        Path(path).write_text("PRIVATE")
        Path(path + ".pub").write_text("PUBLIC")

    monkeypatch.setattr(adb_keygen, "keygen", fake_keygen)
    monkeypatch.setattr(sign_pythonrsa, "PythonRSASigner", lambda pub, priv: object())

    def factory(host, port=5555, default_transport_timeout_s=9.0):
        d = FakeAdbDevice(host, port, default_transport_timeout_s)
        d.connect_result = connect_result
        d.shell_handler = shell_handler
        devices_out.append(d)
        return d

    monkeypatch.setattr(adb_device_async, "AdbDeviceTcpAsync", factory)


def _make_shield(tmp_path, *, adb_enabled=False):
    port = {"id": 4, "kind": "androidtv", "host": "192.168.1.40", "adb_enabled": adb_enabled}
    return remotes.AndroidTVRemote(port, tmp_path / "port4", lambda _: None)


# --------------------------------------------------------------------------------------
# (g) Shield / androidtvremote2 transport health states -> detected and reconnected
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["protocol_none", "transport_closing", "on_con_lost_done", "reconnect_task_done"])
async def test_shield_dead_transport_conditions_detected_and_reconnected(monkeypatch, tmp_path, mode):
    """(g) protocol None / transport closing / on_con_lost done / reconnect task finished -> detected & reconnected."""
    clients: list[FakeAndroidTVClient] = []
    _patch_androidtv(monkeypatch, clients)

    drv = _make_shield(tmp_path, adb_enabled=False)
    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        client = clients[0]
        assert client.connect_calls == 1

        if mode == "protocol_none":
            client._remote_message_protocol = None
        elif mode == "transport_closing":
            client._remote_message_protocol.transport.close()
        elif mode == "on_con_lost_done":
            client._remote_message_protocol.on_con_lost.set_result(OSError("eof"))
        elif mode == "reconnect_task_done":
            # Finish the reconnect task silently (without firing is_available callback).
            client._reconnect_blocker.set()
            await asyncio.sleep(0.01)

        # Pressing a key must detect the bad transport, reconnect once, and send the key once.
        via = await drv.key("DPAD_CENTER")
        assert via == "remote"
        assert drv.state == "connected"
        assert client.connect_calls == 2
        assert client.key_calls == [("DPAD_CENTER", "SHORT")]
    finally:
        await drv.stop()


async def test_shield_reconnect_task_unexpected_exception_triggers_dead_without_unretrieved_warning(
    monkeypatch, tmp_path
):
    """(g) androidtvremote2 reconnect task dying on unexpected exception triggers _dead() cleanly."""
    clients: list[FakeAndroidTVClient] = []
    _patch_androidtv(monkeypatch, clients)

    drv = _make_shield(tmp_path)
    drv.atv = FakeAndroidTVClient("TanchTV", "c", "k", "192.168.1.40")

    # Override keep_reconnecting to create a task that dies on RuntimeError.
    def dying_keep_reconnecting(cb=None):
        async def _boom():
            await asyncio.sleep(0)
            raise RuntimeError("unexpected library crash")

        drv.atv._reconnect_task = asyncio.create_task(_boom())

    drv.atv.keep_reconnecting = dying_keep_reconnecting

    await drv._reconnect()
    assert drv.state == "connected"

    # Let the dying task finish and fire done callback.
    await asyncio.sleep(0.01)
    assert drv.state == "reconnecting"
    await drv.stop()


async def test_shield_send_key_connection_closed_reconnects_and_retries_once(monkeypatch, tmp_path):
    """(g) send_key_command raising ConnectionClosed -> reconnect + retry key exactly once."""
    clients: list[FakeAndroidTVClient] = []
    _patch_androidtv(monkeypatch, clients)

    drv = _make_shield(tmp_path)
    drv.atv = FakeAndroidTVClient("TanchTV", "c", "k", "192.168.1.40")
    await drv._reconnect()
    assert drv.state == "connected"
    assert drv.atv.connect_calls == 1

    # First send raises ConnectionClosed, retry after reconnect succeeds.
    drv.atv.key_errors = [androidtvremote2.ConnectionClosed("Connection closed"), None]

    via = await drv.key("HOME")
    assert via == "remote"
    assert drv.atv.connect_calls == 2
    assert drv.reconnects == 1
    # 1 failed attempt + 1 retry on new connection.
    assert drv.atv.key_calls == [("HOME", "SHORT"), ("HOME", "SHORT")]
    await drv.stop()


async def test_shield_periodic_health_check_recovers_without_key_press(monkeypatch, tmp_path):
    """(e+g) Periodic health check detects dead Shield transport with no key press and no callback."""
    clients: list[FakeAndroidTVClient] = []
    _patch_androidtv(monkeypatch, clients)

    orig_wait_for = asyncio.wait_for
    monkeypatch.setattr(remotes.asyncio, "wait_for", lambda aw, timeout: orig_wait_for(aw, timeout=min(timeout, 0.005)))

    drv = _make_shield(tmp_path)
    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected":
                break
            await asyncio.sleep(0.005)
        client = clients[0]
        assert client.connect_calls == 1

        # Silently mark on_con_lost done with no callback.
        client._remote_message_protocol.on_con_lost.set_result(None)

        for _ in range(80):
            if client.connect_calls >= 2 and drv.state == "connected":
                break
            await asyncio.sleep(0.005)

        assert drv.state == "connected"
        assert client.connect_calls == 2
        assert drv.reconnects == 1
    finally:
        await drv.stop()


async def test_shield_adb_fallback_used_when_remote_dead_and_adb_enabled(monkeypatch, tmp_path):
    """(g) When Android TV remote is dead and adb_enabled=True, key/text/launch fall back to ADB."""
    clients: list[FakeAndroidTVClient] = []
    adb_devices: list[FakeAdbDevice] = []
    _patch_androidtv(monkeypatch, clients)
    _patch_adb(monkeypatch, adb_devices)

    drv = _make_shield(tmp_path, adb_enabled=True)
    # Mark ADB as previously approved so _adb_remote connects automatically.
    (drv.dir / "adb_ok").touch()

    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected" and drv._adb_remote.state == "connected":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        assert drv._adb_remote.state == "connected"

        # Kill Android TV remote and make reconnect fail.
        client = clients[0]
        client.connect_error = androidtvremote2.CannotConnect("offline")
        client.emit_available(False)
        assert drv.state == "reconnecting"

        assert await drv.key("DPAD_LEFT") == "adb"
        assert await drv.text("hello world") == "adb"
        assert await drv.launch("youtube") == "adb"

        cmds = adb_devices[-1].shell_calls
        assert "input keyevent KEYCODE_DPAD_LEFT" in cmds
        assert any("input text" in c for c in cmds)
        assert any("monkey -p com.google.android.youtube.tv 1" in c for c in cmds)

        # Admin status exposes ADB status; non-admin hides ADB details.
        assert drv.status(admin=True)["adb"] == "connected"
        assert "adb" not in drv.status(admin=False)
    finally:
        await drv.stop()
        assert drv._task.done()
        assert drv._adb_remote._task.done()


async def test_shield_power_not_replayed_via_adb_after_attempted_send(monkeypatch, tmp_path):
    """(g) If POWER was already attempted on remote and failed with connection error, do NOT replay on ADB."""
    clients: list[FakeAndroidTVClient] = []
    adb_devices: list[FakeAdbDevice] = []
    _patch_androidtv(monkeypatch, clients)
    _patch_adb(monkeypatch, adb_devices)

    drv = _make_shield(tmp_path, adb_enabled=True)
    (drv.dir / "adb_ok").touch()

    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected" and drv._adb_remote.state == "connected":
                break
            await asyncio.sleep(0.005)

        client = clients[0]
        client.key_errors = [androidtvremote2.ConnectionClosed("Connection closed")]

        with pytest.raises(remotes.RemoteError, match="lost during the command"):
            await drv.key("POWER")

        # Must NOT have sent POWER over ADB after remote already attempted it.
        assert not any("KEYCODE_POWER" in c for c in adb_devices[-1].shell_calls)
    finally:
        await drv.stop()


async def test_BUG_shield_real_androidtvremote2_connection_closed_message_not_recognized(
    monkeypatch, tmp_path
):
    """BUG (BLOCKER): _connection_error() does not check isinstance(exc, androidtvremote2.ConnectionClosed).

    Real androidtvremote2 0.3.3 raises:
      - ConnectionClosed("Called send_key_command after disconnect")
      - ConnectionClosed("Called send_text after disconnect")
      - ConnectionClosed("Called send_launch_app_command after disconnect")
      - ConnectionClosed("Connection has been lost")
    None of those contain the substrings ("not connected", "connection closed", "connection lost",
    "socket.send()"), so _connection_error() returns False and never reconnects, retries, or falls back to ADB!
    """
    drv = _make_shield(tmp_path)
    drv.atv = FakeAndroidTVClient("TanchTV", "c", "k", "192.168.1.40")
    await drv._reconnect()
    assert drv.state == "connected"

    # Exact message raised by androidtvremote2 0.3.3 androidtv_remote.py:419
    drv.atv.key_errors = [
        androidtvremote2.ConnectionClosed("Called send_key_command after disconnect"),
        None,
    ]

    via = await drv.key("HOME")
    assert via == "remote"
    assert drv.atv.connect_calls == 2
    assert drv.reconnects == 1
    await drv.stop()


async def test_firetv_adb_periodic_health_check_and_retry_once(monkeypatch, tmp_path, fake_clock):
    """Fire TV / AdbMixin: periodic 'echo ok' health check detects dead ADB and reconnects; shell retries once."""
    adb_devices: list[FakeAdbDevice] = []
    state = {"health_fail": False, "shell_fail": True}

    def shell_handler(cmd):
        if cmd == "echo ok":
            if state["health_fail"]:
                raise OSError("adb ping failed")
            return "ok\n"
        if state["shell_fail"]:
            state["shell_fail"] = False
            raise OSError("adb tcp reset")
        return ""

    _patch_adb(monkeypatch, adb_devices, shell_handler=shell_handler)
    orig_wait_for = asyncio.wait_for
    async def fast_wait_for(aw, timeout):
        try:
            return await orig_wait_for(aw, timeout=min(timeout, 0.005))
        except TimeoutError:
            fake_clock.advance(timeout)
            raise

    monkeypatch.setattr(remotes.asyncio, "wait_for", fast_wait_for)

    drv = remotes.FireTVRemote({"id": 5, "kind": "firetv", "host": "192.168.1.55"}, tmp_path / "ftv5", lambda _: None)
    (drv.dir / "adb_ok").touch()

    await drv.start()
    try:
        for _ in range(40):
            if drv.state == "connected":
                break
            await asyncio.sleep(0.005)
        assert drv.state == "connected"
        assert len(adb_devices) == 1

        # Key send fails once -> reconnects and retries once.
        via = await drv.key("HOME")
        assert via == "adb"
        assert len(adb_devices) == 2
        assert drv.reconnects == 1
        assert adb_devices[0].close_calls >= 1
        assert "input keyevent KEYCODE_HOME" in adb_devices[1].shell_calls

        # Now fail periodic health checks with no key press -> supervisor reconnects to device #3.
        state["health_fail"] = True
        for _ in range(80):
            if len(adb_devices) >= 3:
                state["health_fail"] = False
                break
            await asyncio.sleep(0.005)
        assert len(adb_devices) >= 3
    finally:
        await drv.stop()


async def test_firetv_adb_approval_releases_lock_and_stop_cancels_wait(monkeypatch, tmp_path):
    drv = remotes.FireTVRemote({"id": 1, "host": "10.0.0.5"}, tmp_path, lambda _: None)
    entered = asyncio.Event()

    async def wait_for_approval(auth_timeout):
        drv.adb = FakeAdbDevice(drv.host)
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(drv, "_open_adb", wait_for_approval)
    pairing = asyncio.create_task(drv.adb_connect())
    await asyncio.wait_for(entered.wait(), 1)
    try:
        with pytest.raises(remotes.RemoteError, match="Pairing is in progress"):
            await asyncio.wait_for(drv.key("HOME"), 1)
        await asyncio.wait_for(drv.stop(), 1)
        assert drv.adb is None
        with pytest.raises(asyncio.CancelledError):
            await pairing
    finally:
        if not pairing.done():
            pairing.cancel()
            await asyncio.gather(pairing, return_exceptions=True)


async def test_firetv_rejected_key_waits_for_pairing(monkeypatch, tmp_path, fake_clock):
    devices = []
    _patch_adb(monkeypatch, devices)
    drv = remotes.FireTVRemote({"host": "192.168.1.55"}, tmp_path, lambda _: None)
    (drv.dir / "adb_ok").touch()
    await drv._reconnect()
    drv._dead("lost connection")

    async def rejected_key(self, *, rsa_keys, auth_timeout_s, auth_callback):
        auth_callback(self)
        raise TimeoutError("waiting for TV approval")

    with monkeypatch.context() as patch:
        patch.setattr(FakeAdbDevice, "connect", rejected_key)
        await drv._reconnect()
        assert drv.state == "needs_pairing"
        assert "Allow" in drv.error
        assert drv.adb is None
        assert not (drv.dir / "adb_ok").exists()
        fake_clock.advance(60)
        await drv._reconnect()
        with pytest.raises(remotes.RemoteError, match="isn't paired"):
            await drv.key("HOME")
        assert len(devices) == 2

    assert await drv.pair_start() == {"done": True}
    assert drv.state == "connected"
    assert (drv.dir / "adb_ok").exists()
    await drv.stop()


async def test_firetv_adb_command_timeout_is_not_replayed(monkeypatch, tmp_path):
    from adb_shell.exceptions import AdbTimeoutError

    def timeout(cmd):
        raise AdbTimeoutError("no response")

    devices = []
    _patch_adb(monkeypatch, devices, shell_handler=timeout)
    drv = remotes.FireTVRemote({"host": "192.168.1.55"}, tmp_path, lambda _: None)
    (drv.dir / "adb_ok").touch()
    await drv._reconnect()
    with pytest.raises(remotes.RemoteError, match="^The command timed out; try again$"):
        await drv.key("HOME")
    assert drv.state == "reconnecting"
    await drv._reconnect()
    assert drv.state == "connected"
    assert devices[0].shell_calls == ["input keyevent KEYCODE_HOME"]
    assert devices[1].shell_calls == []
    await drv.stop()
