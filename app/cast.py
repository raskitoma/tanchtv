"""Cast a port's picture to a Chromecast: Android TV / Google TV boxes (e.g. NVIDIA Shield) have one built in.

How it works: ffmpeg turns the port's stream into HLS (video copied, Opus -> AAC: Chromecast can't play Opus)
in a temp folder; the app serves it at /cast/<token>/index.m3u8 (public: the random token is the credential,
like VLC links); pychromecast tells the box's Default Media Receiver to play that URL from this server's LAN
address. A watcher ends the session when the TV leaves the player (Back/Home, another app), the stream stops
being fetched, or ffmpeg dies.

AirPlay (Apple TV) isn't here: pyatv's play_url fails on tvOS 26 (the Apple TV accepts /play, never fetches
the URL and answers 500), even with Apple's own sample streams.
"""
import asyncio
import logging
import os
import re
import secrets
import shutil
import socket
import time
import uuid
from pathlib import Path

log = logging.getLogger("tanchtv.cast")

CAST_DIR = Path(os.environ.get("CAST_DIR", "/tmp/tanchtv-cast"))
DEFAULT_RECEIVER = "CC1AD845"            # Chromecast Default Media Receiver
FILE_RE = re.compile(r"^(index\.m3u8|s\d{5}\.ts)$")
START_TIMEOUT = 25                       # s: first segments + receiver start
FETCH_TIMEOUT = 30                       # s without the TV fetching the playlist -> end


def local_ip_for(host: str) -> str:
    """This server's address on the route to `host` (host networking: the real LAN address)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


class CastSession:
    def __init__(self, source: dict, target: dict, by: str):
        self.token = secrets.token_urlsafe(18)
        self.dir = CAST_DIR / self.token
        self.source = {"id": source["id"], "name": source["name"]}
        self.target = {"id": target["id"], "name": target["name"], "host": target["host"]}
        self.by = by
        self.started = time.time()
        self.state = "starting"          # starting -> playing -> (ended)
        self.error = ""
        self.last_fetch = time.monotonic()
        self.proc = None
        self.cc = None
        self.task = None
        self.wake = None

    def public(self) -> dict:
        return {"source_id": self.source["id"], "source_name": self.source["name"], "by": self.by,
                "state": self.state, "since": int(self.started), "error": self.error}


class Casts:
    def __init__(self, input_url, http_port: int):
        self.input_url = input_url       # port_id -> ffmpeg input URL (go2rtc RTSP)
        self.http_port = http_port
        self.by_target: dict[int, CastSession] = {}
        self.by_token: dict[str, CastSession] = {}
        self._last_errors: dict[int, tuple] = {}
        shutil.rmtree(CAST_DIR, ignore_errors=True)

    # ---- queries ----
    @staticmethod
    def can_receive(port: dict) -> bool:
        return port["kind"] == "androidtv" and bool(port.get("host"))

    def status(self) -> dict:
        return {tid: s.public() for tid, s in self.by_target.items()}

    def file(self, token: str, name: str):
        s = self.by_token.get(token)
        if not s or not FILE_RE.match(name):
            return None
        p = s.dir / name
        if name == "index.m3u8":
            s.last_fetch = time.monotonic()
        return p if p.exists() else None

    # ---- start / stop ----
    async def start(self, source: dict, target: dict, by: str, wake=None) -> CastSession:
        """wake: optional coroutine function that wakes the target TV (its Chromecast won't start a player
        while the box is asleep)."""
        if source["id"] == target["id"]:
            raise ValueError("A TV can't show its own picture: pick another TV.")
        if not self.can_receive(target):
            raise ValueError(f"{target['name']} can't receive a cast (only Android TV boxes can).")
        if source["id"] in self.by_target:
            raise ValueError(f"{source['name']} is showing a cast right now: stop that first.")
        if target["id"] in self.by_target:
            await self.stop(target["id"], "replaced")
        s = CastSession(source, target, by)
        s.wake = wake
        self.by_target[target["id"]] = s
        self.by_token[s.token] = s
        s.task = asyncio.create_task(self._run(s))
        log.info("cast: %s -> %s (by %s)", source["name"], target["name"], by)
        return s

    async def stop(self, target_id: int, reason: str = "stopped"):
        s = self.by_target.get(target_id)
        if not s:
            return False
        if s.task and not s.task.done() and s.task is not asyncio.current_task():
            s.task.cancel()
            try:
                await s.task
            except BaseException:  # noqa: BLE001
                pass
        await self._teardown(s, reason)
        return True

    async def drop_port(self, port_id: int):
        """A port was removed: stop casts to it and casts of its picture."""
        for tid, s in list(self.by_target.items()):
            if port_id in (tid, s.source["id"]):
                await self.stop(tid, "port removed")

    async def shutdown(self):
        for tid in list(self.by_target):
            await self.stop(tid, "app stopping")

    # ---- internals ----
    async def _run(self, s: CastSession):
        try:
            s.dir.mkdir(parents=True, exist_ok=True)
            s.proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-fflags", "nobuffer", "-rtsp_transport", "tcp", "-i", self.input_url(s.source["id"]),
                "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
                "-hls_flags", "delete_segments+independent_segments",
                "-hls_segment_filename", str(s.dir / "s%05d.ts"), str(s.dir / "index.m3u8"),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            t0 = time.monotonic()
            while len(list(s.dir.glob("s*.ts"))) < 2:
                if s.proc.returncode is not None:
                    raise RuntimeError(f"Couldn't read the picture of {s.source['name']}.")
                if time.monotonic() - t0 > START_TIMEOUT:
                    raise RuntimeError(f"The picture of {s.source['name']} didn't start in time.")
                await asyncio.sleep(0.5)

            host = s.target["host"]
            url = f"http://{local_ip_for(host)}:{self.http_port}/cast/{s.token}/index.m3u8"
            if s.wake:
                try:
                    if await s.wake():
                        await asyncio.sleep(6)       # give the box time to come out of standby
                except Exception as e:  # noqa: BLE001
                    log.info("cast: couldn't wake %s first (%s)", s.target["name"], e)
            s.cc = await asyncio.to_thread(self._connect, host)
            try:
                await self._play(s, url, f"TanchTV · {s.source['name']}")
            except RuntimeError:
                await asyncio.sleep(4)               # still waking up: one more try
                await self._play(s, url, f"TanchTV · {s.source['name']}")
            s.state, s.last_fetch = "playing", time.monotonic()
            log.info("cast: %s is playing on %s", s.source["name"], s.target["name"])

            seen_playing = False
            while True:
                await asyncio.sleep(3)
                if s.proc.returncode is not None:
                    raise RuntimeError(f"The picture of {s.source['name']} stopped.")
                if s.cc.app_id != DEFAULT_RECEIVER:
                    raise _Ended("closed on the TV")
                st = s.cc.media_controller.status
                if st.player_state in ("PLAYING", "BUFFERING"):
                    seen_playing = True
                elif seen_playing and st.player_state == "IDLE":
                    raise _Ended(f"the TV stopped playing ({st.idle_reason or 'idle'})")
                if time.monotonic() - s.last_fetch > FETCH_TIMEOUT:
                    raise _Ended("the TV stopped fetching the stream")
        except asyncio.CancelledError:
            raise
        except _Ended as e:
            log.info("cast to %s ended: %s", s.target["name"], e)
            await self._teardown(s, str(e))
        except Exception as e:  # noqa: BLE001
            known = isinstance(e, (RuntimeError, ValueError)) and not isinstance(e, NotImplementedError)
            s.error = (str(e) if known else "") or f"Cast failed ({type(e).__name__})."
            log.warning("cast to %s failed: %s", s.target["name"], e)
            await self._teardown(s, "failed")

    @staticmethod
    def _connect(host):
        import pychromecast
        # No mDNS discovery (on TrueNAS another service holds port 5353): connect straight to the cast port.
        cc = pychromecast.get_chromecast_from_host((host, 8009, uuid.uuid4(), None, None), timeout=10)
        cc.start()
        cc.wait(15)
        if cc.status is None:
            cc.disconnect(2)
            raise RuntimeError(f"{host} didn't answer as a Chromecast (is Chromecast built-in on?).")
        return cc

    async def _play(self, s, url, title):
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def cb(ok, resp):
            loop.call_soon_threadsafe(lambda: done.done() or done.set_result((ok, resp)))
        s.cc.media_controller.play_media(url, "application/x-mpegURL", title=title, stream_type="LIVE",
                                         callback_function=cb)
        try:
            ok, _ = await asyncio.wait_for(done, START_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"{s.target['name']} didn't start the player.") from None
        if not ok:
            raise RuntimeError(f"{s.target['name']} refused to play the stream.")

    async def _teardown(self, s: CastSession, reason: str):
        if self.by_target.get(s.target["id"]) is s:
            del self.by_target[s.target["id"]]
            if s.error:                    # keep a failed session visible for a moment, so the UI can say why
                self._last_errors[s.target["id"]] = (time.monotonic(), s.error)
        self.by_token.pop(s.token, None)
        s.state = "ended"
        cc, s.cc = s.cc, None
        if cc is not None:
            def close():
                try:
                    # Only close the player if it's still ours: never quit an app someone else opened since.
                    st = cc.media_controller.status
                    if cc.app_id == DEFAULT_RECEIVER and s.token in (st.content_id or ""):
                        cc.quit_app()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    cc.disconnect(5)
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.to_thread(close)
        if s.proc and s.proc.returncode is None:
            s.proc.kill()
            try:
                await asyncio.wait_for(s.proc.wait(), 5)
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(s.dir, ignore_errors=True)
        log.info("cast to %s: %s", s.target["name"], reason)

    def last_error(self, target_id):
        """The error of a cast to this TV that failed in the last 30 s, if any."""
        e = self._last_errors.get(target_id)
        if e and time.monotonic() - e[0] < 30:
            return e[1]
        return ""


class _Ended(Exception):
    pass
