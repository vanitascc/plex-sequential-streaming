"""HTTP API, the blocking byte-range server, and static UI."""
import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import re
from urllib.parse import quote

from aiohttp import web

from .clients import ArrQueue, Qbit, QbitError
from .config import Config
from .plexauth import COOKIE, SESSION_DAYS, AuthError, PlexAuth
from .torrents import TorrentState, is_video
from .transcode import Transcoder

log = logging.getLogger("pss.web")

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
RAW_WAIT = 300          # seconds a read waits for missing pieces before ending the response
CHUNK = 1 << 20
HASH_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
SUB_EXT = {".srt", ".ass", ".ssa", ".vtt"}
LANG_TOKENS = {
    "en": "eng", "eng": "eng", "english": "eng", "ja": "jpn", "jp": "jpn", "jpn": "jpn", "japanese": "jpn",
    "es": "spa", "spa": "spa", "spanish": "spa", "fr": "fre", "fre": "fre", "fra": "fre", "french": "fre",
    "de": "ger", "ger": "ger", "deu": "ger", "german": "ger", "it": "ita", "ita": "ita", "italian": "ita",
    "pt": "por", "por": "por", "portuguese": "por", "ru": "rus", "rus": "rus", "russian": "rus",
    "zh": "chi", "chi": "chi", "zho": "chi", "chinese": "chi", "ko": "kor", "kor": "kor", "korean": "kor",
    "ar": "ara", "ara": "ara", "arabic": "ara", "nl": "dut", "dut": "dut", "dutch": "dut",
}
MIME = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".m4v": "video/mp4", ".avi": "video/x-msvideo",
        ".webm": "video/webm", ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".mov": "video/quicktime"}


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.qbit = Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass, cfg.qbit_verify_tls)
        self.arr = ArrQueue((cfg.radarr_url, cfg.radarr_key), (cfg.sonarr_url, cfg.sonarr_key))
        self.state = TorrentState(cfg, self.qbit)
        self.tx = Transcoder(cfg, self.internal_raw_url)
        self.auth = PlexAuth(cfg.secret, cfg.plex_url, cfg.plex_allow)

    # ---------- tokens / auth ----------

    def token(self, h: str, idx: int) -> str:
        return hmac.new(self.cfg.secret.encode(), f"{h}:{idx}".encode(), hashlib.sha256).hexdigest()[:32]

    def internal_raw_url(self, h: str, idx: int) -> str:
        return f"http://127.0.0.1:{self.cfg.port}/raw/{h}/{idx}/file?t={self.token(h, idx)}"

    def _user(self, request: web.Request) -> dict | None:
        return self.auth.read_cookie(request.cookies.get(COOKIE))

    def _token_ok(self, request: web.Request) -> bool:
        m = request.match_info
        try:
            return hmac.compare_digest(request.query.get("t", ""), self.token(m["h"], int(m["idx"])))
        except (KeyError, ValueError):
            return False

    @web.middleware
    async def auth_mw(self, request: web.Request, handler):
        path = request.path
        if path.startswith(("/hls/", "/static/", "/auth/")) or path == "/login":
            return await handler(request)           # hls: session ids are unguessable
        if path.startswith(("/raw/", "/m3u/")):
            if self._token_ok(request) or self._user(request):
                return await handler(request)
            raise web.HTTPForbidden()
        user = self._user(request)
        if not user:
            if path.startswith("/api/"):
                return web.json_response({"error": "Not signed in"}, status=401)
            raise web.HTTPFound("/login")
        request["user"] = user
        return await handler(request)

    # ---------- sign-in ----------

    def _set_session(self, request: web.Request, resp: web.StreamResponse, user: dict):
        resp.set_cookie(COOKIE, self.auth.make_cookie(user), max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="Lax", secure=request.secure, path="/")

    async def login_page(self, request):
        if self._user(request):
            raise web.HTTPFound("/")
        return web.FileResponse(os.path.join(STATIC, "login.html"), headers={"Cache-Control": "no-cache"})

    async def auth_methods(self, request):
        return web.json_response({"plex": self.cfg.auth != "password", "password": bool(self.cfg.password)})

    async def plex_pin(self, request):
        if self.cfg.auth == "password":
            raise web.HTTPNotFound()
        body = await request.json() if request.can_read_body else {}
        fwd = body.get("forward")
        origin = f"{request.scheme}://{request.host}"
        if fwd and not fwd.startswith(origin + "/"):
            fwd = None                              # only ever send Plex back to ourselves
        try:
            return web.json_response(await self.auth.create_pin(fwd))
        except AuthError as e:
            return web.json_response({"error": str(e)}, status=502)

    async def plex_pin_check(self, request):
        try:
            user = await self.auth.check_pin(int(request.match_info["pin"]))
        except AuthError as e:
            return web.json_response({"error": str(e)}, status=403)
        if not user:
            return web.json_response({"pending": True})
        resp = web.json_response({"ok": True, "user": user})
        self._set_session(request, resp, user)
        return resp

    async def password_login(self, request):
        body = await request.json()
        if not self.cfg.password or not hmac.compare_digest(str(body.get("password", "")), self.cfg.password):
            await asyncio.sleep(1.5)                # slow down guessing
            return web.json_response({"error": "Wrong password"}, status=403)
        user = {"id": 0, "name": "Password user", "thumb": None, "owner": True, "via": "password"}
        resp = web.json_response({"ok": True, "user": user})
        self._set_session(request, resp, user)
        return resp

    async def logout(self, request):
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    async def me(self, request):
        return web.json_response(request["user"])

    @web.middleware
    async def error_mw(self, request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except QbitError as e:
            log.warning("qbit error on %s: %s", request.path, e)
            return web.json_response({"error": f"qBittorrent: {e}"}, status=502)
        except (KeyError, ValueError) as e:
            return web.json_response({"error": str(e)}, status=400)
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=500)

    # ---------- helpers ----------

    @staticmethod
    def _hash(request) -> str:
        h = request.match_info["h"].lower()
        if not HASH_RE.match(h):
            raise web.HTTPBadRequest(text="bad hash")
        return h

    async def _video_files(self, h: str) -> list[dict]:
        _, files = await self.state.layout(h)
        vids = [f for f in files if is_video(f["name"])]
        return sorted(vids, key=lambda f: f["name"].lower())

    async def _sidecar_subs(self, h: str, video_name: str) -> list[dict]:
        """Subtitle files shipped next to the video (Movie.en.srt, Subs/English.srt, ...)."""
        _, files = await self.state.layout(h)
        subs = [f for f in files if os.path.splitext(f["name"].lower())[1] in SUB_EXT]
        vids = await self._video_files(h)
        stem = os.path.splitext(os.path.basename(video_name))[0].lower()
        out = []
        for f in subs:
            base = os.path.basename(f["name"])
            low = base.lower()
            # in multi-episode packs only offer subs that belong to this episode
            if len(vids) > 1 and not low.startswith(stem) and stem not in f["name"].lower():
                continue
            tokens = os.path.splitext(low)[0].replace("_", ".").replace(" ", ".").split(".")
            lang = next((t for t in reversed(tokens[1:] if low.startswith(stem) else tokens) if t in LANG_TOKENS), None)
            out.append({
                "n": f"ext:{f['index']}", "codec": os.path.splitext(low)[1][1:], "lang": LANG_TOKENS.get(lang),
                "title": base, "default": False, "forced": "forced" in tokens, "text": True, "external": True,
            })
        return out

    # ---------- API ----------

    async def items(self, request):
        infos, arr = await asyncio.gather(self.state.all_info(), self.arr.lookup())
        active = {s.h for s in self.tx.sessions.values()}
        out = []
        for h, t in infos.items():
            if t.get("progress", 0) >= 1.0 and h not in arr and h not in active:
                continue
            try:
                vids = await self._video_files(h)
            except QbitError:
                continue
            if not vids:
                continue
            meta = arr.get(h, {})
            out.append({
                "hash": h,
                "name": t.get("name"),
                "title": meta.get("title") or t.get("name"),
                "subtitle": meta.get("subtitle") or "",
                "poster": meta.get("poster"),
                "kind": meta.get("kind") or "other",
                "category": t.get("category"),
                "progress": t.get("progress", 0),
                "dlspeed": t.get("dlspeed", 0),
                "eta": t.get("eta") if t.get("eta", 8640000) < 8640000 else None,
                "size": t.get("size", 0),
                "state": t.get("state"),
                "seq_dl": t.get("seq_dl"),
                "num_seeds": t.get("num_seeds"),
                "video_files": len(vids),
                "playing": h in active,
            })
        out.sort(key=lambda x: (not x["playing"], x["progress"] >= 1, -x["progress"]))
        return web.json_response(out)

    async def item(self, request):
        h = self._hash(request)
        info = await self.state.info(h)
        if not info:
            raise web.HTTPNotFound(text="torrent not found")
        arr = (await self.arr.lookup()).get(h, {})
        files = []
        for f in await self._video_files(h):
            idx = f["index"]
            fl = await self.state.file(h, idx)
            head = await self.state.available_from(h, idx, 0)
            files.append({
                "index": idx,
                "name": os.path.basename(f["name"]),
                "size": fl.size,
                "progress": f.get("progress", 0),
                "priority": f.get("priority"),
                "head_bytes": head,
                "map": await self.state.file_map(h, idx, 120),
                "probed": self.tx._probe_cache.get((h, idx)),
            })
        return web.json_response({
            "hash": h, "name": info.get("name"),
            "title": arr.get("title") or info.get("name"), "subtitle": arr.get("subtitle") or "",
            "poster": arr.get("poster"),
            "progress": info.get("progress"), "dlspeed": info.get("dlspeed"),
            "eta": info.get("eta") if info.get("eta", 8640000) < 8640000 else None,
            "state": info.get("state"), "seq_dl": info.get("seq_dl"),
            "f_l_piece_prio": info.get("f_l_piece_prio"),
            "files": files,
        })

    async def prepare(self, request):
        h = self._hash(request)
        idx = int(request.match_info["idx"])
        await self.state.file(h, idx)
        await self.qbit.ensure_streaming_mode(h, idx)
        self.state.invalidate(h)
        return web.json_response({"ok": True})

    async def probe(self, request):
        h = self._hash(request)
        idx = int(request.match_info["idx"])
        res = dict(await self.tx.probe(h, idx))
        fl = await self.state.file(h, idx)
        res["subs"] = res["subs"] + await self._sidecar_subs(h, fl.name)
        return web.json_response(res)

    async def links(self, request):
        h = self._hash(request)
        idx = int(request.match_info["idx"])
        fl = await self.state.file(h, idx)
        name = quote(os.path.basename(fl.name))
        base = f"{request.scheme}://{request.host}"
        raw = f"{base}/raw/{h}/{idx}/{name}?t={self.token(h, idx)}"
        return web.json_response({"raw": raw, "m3u": f"{base}/m3u/{h}/{idx}/stream.m3u?t={self.token(h, idx)}"})

    async def m3u(self, request):
        h = self._hash(request)
        idx = int(request.match_info["idx"])
        fl = await self.state.file(h, idx)
        name = os.path.basename(fl.name)
        raw = f"{request.scheme}://{request.host}/raw/{h}/{idx}/{quote(name)}?t={self.token(h, idx)}"
        body = f"#EXTM3U\n#EXTINF:-1,{name}\n{raw}\n"
        return web.Response(text=body, content_type="audio/x-mpegurl",
                            headers={"Content-Disposition": f'attachment; filename="{h[:8]}-{idx}.m3u"'})

    async def create_session(self, request):
        body = await request.json()
        h = body["hash"].lower()
        if not HASH_RE.match(h):
            raise ValueError("bad hash")
        sub, ext_sub = body.get("sub"), None
        if isinstance(sub, str) and sub.startswith("ext:"):
            ext_sub, sub = int(sub[4:]), None
            await self.state.file(h, ext_sub)
            await self.qbit.set_file_priority(h, ext_sub, 7)
        elif sub is not None and sub != "":
            sub = int(sub)
        else:
            sub = None
        sess = await self.tx.create(
            h, int(body["index"]), float(body.get("start", 0)), int(body.get("audio", 0)),
            sub, body.get("replace"), ext_sub=ext_sub,
        )
        return web.json_response(await self.tx.status(sess.sid))

    async def session_status(self, request):
        st = await self.tx.status(request.match_info["sid"])
        if not st:
            raise web.HTTPNotFound()
        return web.json_response(st)

    async def delete_session(self, request):
        await self.tx.stop(request.match_info["sid"])
        return web.json_response({"ok": True})

    async def hls(self, request):
        p = self.tx.file_path(request.match_info["sid"], request.match_info["name"])
        if not p:
            raise web.HTTPNotFound()
        for _ in range(60):                      # playlist / subs may not exist for a few seconds
            if os.path.exists(p):
                break
            await asyncio.sleep(0.5)
        else:
            raise web.HTTPNotFound()
        name = request.match_info["name"]
        if name.endswith(".m3u8") or name.endswith(".vtt"):
            with open(p, "rb") as fh:
                data = fh.read()
            ctype = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "text/vtt"
            return web.Response(body=data, content_type=ctype, headers={"Cache-Control": "no-store"})
        return web.FileResponse(p, headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"})

    # ---------- raw byte server ----------

    async def raw(self, request):
        h = self._hash(request)
        idx = int(request.match_info["idx"])
        fl = await self.state.file(h, idx)
        size = fl.size
        start, end = 0, size - 1
        rng = request.headers.get("Range")
        status = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if not m:
                raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
            a, b = m.groups()
            if a == "":                         # suffix range: last N bytes
                start, end = max(0, size - int(b)), size - 1
            else:
                start = int(a)
                end = min(int(b), size - 1) if b else size - 1
            if start >= size or start > end:
                raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
            status = 206
        ext = os.path.splitext(fl.name)[1].lower()
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": MIME.get(ext) or mimetypes.guess_type(fl.name)[0] or "application/octet-stream",
            "Content-Length": str(end - start + 1),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        resp = web.StreamResponse(status=status, headers=headers)
        await resp.prepare(request)
        if request.method == "HEAD":
            return resp

        loop = asyncio.get_running_loop()
        fd = None
        pos = start
        try:
            while pos <= end:
                n = await self.state.wait_available(h, idx, pos, RAW_WAIT)
                if n <= 0:
                    log.info("raw %s/%d: gave up waiting at byte %d", h[:8], idx, pos)
                    break
                if fd is None:
                    path = await self.state.host_path(h, idx)
                    if not path:
                        self.state.invalidate(h)
                        await asyncio.sleep(1)
                        continue
                    fd = os.open(path, os.O_RDONLY)
                n = min(n, end - pos + 1, CHUNK)
                data = await loop.run_in_executor(None, os.pread, fd, n, pos)
                if not data:
                    # file shorter than expected (moved/replaced) -> reopen next round
                    os.close(fd)
                    fd = None
                    self.state.invalidate(h)
                    await asyncio.sleep(0.5)
                    continue
                await resp.write(data)
                pos += len(data)
        except ConnectionError:
            pass                                # player closed the connection (seek/stop)
        finally:
            if fd is not None:
                os.close(fd)
        return resp

    async def index(self, request):
        return web.FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})

    # ---------- lifecycle ----------

    async def on_startup(self, app):
        await self.qbit.start()
        await self.arr.start()
        await self.tx.start()
        if self.cfg.auth != "password":
            await self.auth.start()

    async def on_cleanup(self, app):
        await self.tx.close()
        await self.qbit.close()
        await self.arr.close()
        await self.auth.close()

    def build(self) -> web.Application:
        app = web.Application(middlewares=[self.error_mw, self.auth_mw])
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/login", self.login_page)
        r.add_get("/auth/methods", self.auth_methods)
        r.add_post("/auth/plex/pin", self.plex_pin)
        r.add_get("/auth/plex/pin/{pin}", self.plex_pin_check)
        r.add_post("/auth/password", self.password_login)
        r.add_post("/auth/logout", self.logout)
        r.add_get("/api/me", self.me)
        r.add_static("/static/", STATIC)
        r.add_get("/api/items", self.items)
        r.add_get("/api/items/{h}", self.item)
        r.add_post("/api/items/{h}/files/{idx}/prepare", self.prepare)
        r.add_get("/api/items/{h}/files/{idx}/probe", self.probe)
        r.add_get("/api/items/{h}/files/{idx}/links", self.links)
        r.add_get("/m3u/{h}/{idx}/stream.m3u", self.m3u)
        r.add_post("/api/sessions", self.create_session)
        r.add_get("/api/sessions/{sid}", self.session_status)
        r.add_delete("/api/sessions/{sid}", self.delete_session)
        r.add_get("/hls/{sid}/{name}", self.hls)
        r.add_route("GET", "/raw/{h}/{idx}/{name}", self.raw)
        r.add_route("HEAD", "/raw/{h}/{idx}/{name}", self.raw)
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)
        return app
