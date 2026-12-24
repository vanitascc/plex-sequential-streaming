"""ffprobe + ffmpeg HLS sessions reading from our own blocking byte server."""
import asyncio
import json
import logging
import os
import shutil
import signal
import time
import uuid
from dataclasses import dataclass, field

from .config import Config

log = logging.getLogger("pss.transcode")

TS_MUX_DELAY = 1.4          # ffmpeg's mpegts muxer shifts output timestamps by muxdelay+muxpreload
TEXT_SUBS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
COPYABLE_PIX = {"yuv420p", "yuvj420p"}
IDLE_TIMEOUT = 120


@dataclass
class Session:
    sid: str
    h: str
    idx: int
    start: float
    dir: str
    video_mode: str
    proc: asyncio.subprocess.Process | None = None
    sub_proc: asyncio.subprocess.Process | None = None
    has_subs: bool = False
    base: float | None = None       # source timestamp shown at player currentTime == 0
    last_access: float = field(default_factory=time.monotonic)
    error: str | None = None

    def touch(self):
        self.last_access = time.monotonic()


class Transcoder:
    def __init__(self, cfg: Config, raw_url):
        self.cfg = cfg
        self.raw_url = raw_url      # fn(h, idx) -> internal URL with auth token
        self.root = os.path.join(cfg.data_dir, "transcode")
        self.sessions: dict[str, Session] = {}
        self.vaapi = False
        self._probe_cache: dict[tuple[str, int], dict] = {}
        self._probe_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._reaper: asyncio.Task | None = None

    async def start(self):
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, exist_ok=True)
        if self.cfg.hwaccel in ("auto", "vaapi") and os.path.exists(self.cfg.vaapi_device):
            self.vaapi = await self._test_vaapi()
        log.info("video encoder: %s", "h264_vaapi" if self.vaapi else "libx264")
        self._reaper = asyncio.create_task(self._reap_loop())

    async def close(self):
        if self._reaper:
            self._reaper.cancel()
        for sid in list(self.sessions):
            await self.stop(sid)

    async def _test_vaapi(self) -> bool:
        p = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-vaapi_device", self.cfg.vaapi_device,
            "-f", "lavfi", "-i", "testsrc=duration=1:size=1280x720:rate=24",
            "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        return (await p.wait()) == 0

    # ---------- probing ----------

    async def probe(self, h: str, idx: int) -> dict:
        key = (h, idx)
        async with self._probe_locks.setdefault(key, asyncio.Lock()):
            if key in self._probe_cache:
                return self._probe_cache[key]
            p = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                self.raw_url(h, idx),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(p.communicate(), timeout=180)
            except asyncio.TimeoutError:
                p.kill()
                raise RuntimeError("Timed out reading the file header (is the torrent stalled?)")
            if p.returncode != 0:
                raise RuntimeError(f"ffprobe failed: {err.decode(errors='replace')[-300:]}")
            data = json.loads(out)
            fmt = data.get("format", {})
            res = {
                "duration": float(fmt.get("duration") or 0),
                "start_time": float(fmt.get("start_time") or 0),
                "bitrate": int(fmt.get("bit_rate") or 0),
                "video": None, "audio": [], "subs": [],
            }
            a_i = s_i = 0
            for st in data.get("streams", []):
                tags = st.get("tags") or {}
                ct = st.get("codec_type")
                if ct == "video" and res["video"] is None and not st.get("disposition", {}).get("attached_pic"):
                    res["video"] = {
                        "codec": st.get("codec_name"), "pix_fmt": st.get("pix_fmt"),
                        "width": st.get("width"), "height": st.get("height"),
                    }
                elif ct == "audio":
                    res["audio"].append({
                        "n": a_i, "codec": st.get("codec_name"), "channels": st.get("channels"),
                        "lang": tags.get("language"), "title": tags.get("title"),
                        "default": bool(st.get("disposition", {}).get("default")),
                    })
                    a_i += 1
                elif ct == "subtitle":
                    res["subs"].append({
                        "n": s_i, "codec": st.get("codec_name"),
                        "lang": tags.get("language"), "title": tags.get("title"),
                        "default": bool(st.get("disposition", {}).get("default")),
                        "forced": bool(st.get("disposition", {}).get("forced")),
                        "text": st.get("codec_name") in TEXT_SUBS,
                    })
                    s_i += 1
            if res["video"] is None:
                raise RuntimeError("No video stream found")
            v = res["video"]
            res["direct_video"] = v["codec"] == "h264" and v["pix_fmt"] in COPYABLE_PIX
            self._probe_cache[key] = res
            return res

    # ---------- sessions ----------

    def _video_args(self, info: dict) -> tuple[list[str], list[str], str]:
        """Returns (pre-input args, output video args, mode label)."""
        if info["direct_video"]:
            return [], ["-c:v", "copy"], "copy"
        keyframes = ["-force_key_frames", "expr:gte(t,n_forced*4)"]
        scale = "scale=-2:'min(1080,ih)'"
        if self.vaapi:
            return (
                ["-vaapi_device", self.cfg.vaapi_device],
                ["-vf", f"{scale},format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "22", *keyframes],
                "vaapi",
            )
        return (
            [],
            ["-vf", f"{scale},format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "21", "-profile:v", "high", *keyframes],
            "x264",
        )

    async def create(self, h: str, idx: int, start: float, audio: int, sub: int | None,
                     replace: str | None = None, ext_sub: int | None = None) -> Session:
        if replace and replace in self.sessions:
            await self.stop(replace)
        while len(self.sessions) >= self.cfg.max_sessions:
            oldest = min(self.sessions.values(), key=lambda s: s.last_access)
            await self.stop(oldest.sid)

        info = await self.probe(h, idx)
        start = max(0.0, min(start, max(0.0, info["duration"] - 5)))
        abs_start = start + info["start_time"]
        pre, vargs, mode = self._video_args(info)
        sid = uuid.uuid4().hex
        d = os.path.join(self.root, sid)
        os.makedirs(d)
        url = self.raw_url(h, idx)
        net_in = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "30"]

        audio_map = ["-map", f"0:a:{audio}", "-c:a", "aac", "-ac", "2", "-b:a", "192k"] if info["audio"] else []
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", *pre,
            *net_in, "-copyts", "-ss", f"{abs_start:.3f}", "-i", url,
            "-map", "0:v:0", *vargs, *audio_map,
            "-max_muxing_queue_size", "4096",
            "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event", "-hls_list_size", "0",
            "-hls_segment_filename", os.path.join(d, "seg%05d.ts"), os.path.join(d, "index.m3u8"),
        ]
        sess = Session(sid=sid, h=h, idx=idx, start=start, dir=d, video_mode=mode)
        sess.proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        asyncio.create_task(self._watch(sess, sess.proc, "ffmpeg"))

        if sub is not None and any(s["n"] == sub and s["text"] for s in info["subs"]):
            sess.has_subs = True
            scmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *net_in,
                "-copyts", "-ss", f"{abs_start:.3f}", "-i", url,
                "-map", f"0:s:{sub}", "-c:s", "webvtt", "-flush_packets", "1",
                "-f", "webvtt", os.path.join(d, "subs.vtt"),
            ]
            sess.sub_proc = await asyncio.create_subprocess_exec(
                *scmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            asyncio.create_task(self._watch(sess, sess.sub_proc, "subs"))
        elif ext_sub is not None:
            # Sidecar subtitle file: convert the whole (small) file, shifted onto the source timeline.
            sess.has_subs = True
            scmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *net_in,
                "-itsoffset", f"{info['start_time']:.3f}", "-i", self.raw_url(h, ext_sub),
                "-c:s", "webvtt", "-f", "webvtt", os.path.join(d, "subs.vtt"),
            ]
            sess.sub_proc = await asyncio.create_subprocess_exec(
                *scmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            asyncio.create_task(self._watch(sess, sess.sub_proc, "subs"))

        self.sessions[sid] = sess
        log.info("session %s: %s file %d from %.1fs video=%s audio=%s subs=%s",
                 sid[:8], h[:8], idx, start, mode, audio, f"ext:{ext_sub}" if ext_sub is not None else sub)
        return sess

    async def _watch(self, sess: Session, proc, label: str):
        _, err = await proc.communicate()
        if proc.returncode not in (0, -signal.SIGTERM, -signal.SIGKILL, 255):
            msg = err.decode(errors="replace").strip().splitlines()[-3:]
            log.warning("session %s %s exited %s: %s", sess.sid[:8], label, proc.returncode, " | ".join(msg))
            if label == "ffmpeg":
                sess.error = " ".join(msg)[-300:] or f"ffmpeg exited {proc.returncode}"

    async def status(self, sid: str) -> dict | None:
        sess = self.sessions.get(sid)
        if not sess:
            return None
        sess.touch()
        playlist = os.path.join(sess.dir, "index.m3u8")
        ready = os.path.exists(playlist) and "#EXTINF" in open(playlist).read()
        if ready and sess.base is None:
            sess.base = await self._segment_start(os.path.join(sess.dir, "seg00000.ts"))
        info = self._probe_cache.get((sess.h, sess.idx), {})
        st = info.get("start_time", 0.0)
        return {
            "sid": sid, "ready": ready and sess.base is not None,
            # media time (seconds from the beginning of the file) at player currentTime 0
            "offset": (sess.base - st) if sess.base is not None else sess.start,
            "requested_start": sess.start,
            "video_mode": sess.video_mode, "has_subs": sess.has_subs,
            "finished": sess.proc is not None and sess.proc.returncode is not None,
            "error": sess.error,
        }

    async def _segment_start(self, path: str) -> float | None:
        if not os.path.exists(path):
            return None
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "stream=start_time", "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await p.communicate()
        try:
            starts = [float(s["start_time"]) for s in json.loads(out).get("streams", []) if s.get("start_time")]
        except (ValueError, KeyError):
            return None
        return (min(starts) - TS_MUX_DELAY) if starts else None

    def file_path(self, sid: str, name: str) -> str | None:
        sess = self.sessions.get(sid)
        if not sess or "/" in name or name.startswith("."):
            return None
        sess.touch()
        return os.path.join(sess.dir, name)

    async def stop(self, sid: str):
        sess = self.sessions.pop(sid, None)
        if not sess:
            return
        for p in (sess.proc, sess.sub_proc):
            if p and p.returncode is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(p.wait(), 5)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        shutil.rmtree(sess.dir, ignore_errors=True)
        log.info("session %s stopped", sid[:8])

    async def _reap_loop(self):
        while True:
            await asyncio.sleep(15)
            now = time.monotonic()
            for sid, s in list(self.sessions.items()):
                if now - s.last_access > IDLE_TIMEOUT:
                    await self.stop(sid)
