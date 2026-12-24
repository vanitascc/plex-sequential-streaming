"""Thin async clients for qBittorrent and Sonarr/Radarr."""
import asyncio
import logging
import time

import aiohttp

log = logging.getLogger("pss.clients")


class QbitError(Exception):
    pass


class Qbit:
    def __init__(self, url: str, user: str, password: str, verify_tls: bool):
        self.url = url
        self.user = user
        self.password = password
        self.ssl = None if verify_tls else False
        self._session: aiohttp.ClientSession | None = None
        self._login_lock = asyncio.Lock()
        self._logged_in = False

    async def start(self):
        self._session = aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=15),
            # qBittorrent rejects requests whose Referer/Origin doesn't match its host
            headers={"Referer": self.url},
        )

    async def close(self):
        if self._session:
            await self._session.close()

    async def _login(self):
        async with self._login_lock:
            if self._logged_in:
                return
            async with self._session.post(
                f"{self.url}/api/v2/auth/login",
                data={"username": self.user, "password": self.password},
                ssl=self.ssl,
            ) as r:
                body = await r.text()
                if r.status != 200 or body.strip() != "Ok.":
                    raise QbitError(f"qBittorrent login failed ({r.status}): {body[:100]}")
            self._logged_in = True

    async def _req(self, method: str, path: str, *, retry=True, **kw):
        if not self._logged_in:
            await self._login()
        async with self._session.request(method, f"{self.url}/api/v2/{path}", ssl=self.ssl, **kw) as r:
            if r.status == 403 and retry:
                self._logged_in = False
                return await self._req(method, path, retry=False, **kw)
            if r.status != 200:
                raise QbitError(f"{path}: HTTP {r.status} {(await r.text())[:200]}")
            if "json" in r.headers.get("Content-Type", ""):
                return await r.json()
            return await r.text()

    async def torrents(self, hashes: list[str] | None = None) -> list[dict]:
        params = {"hashes": "|".join(hashes)} if hashes else {}
        return await self._req("GET", "torrents/info", params=params)

    async def files(self, h: str) -> list[dict]:
        return await self._req("GET", "torrents/files", params={"hash": h})

    async def properties(self, h: str) -> dict:
        return await self._req("GET", "torrents/properties", params={"hash": h})

    async def piece_states(self, h: str) -> list[int]:
        return await self._req("GET", "torrents/pieceStates", params={"hash": h})

    async def ensure_streaming_mode(self, h: str, file_index: int):
        """Sequential download + first/last piece priority, and top priority for the chosen file."""
        info = (await self.torrents([h]) or [None])[0]
        if info is None:
            raise QbitError("torrent not found")
        if not info.get("seq_dl"):
            await self._req("POST", "torrents/toggleSequentialDownload", data={"hashes": h})
        if not info.get("f_l_piece_prio"):
            await self._req("POST", "torrents/toggleFirstLastPiecePrio", data={"hashes": h})
        await self._req("POST", "torrents/filePrio", data={"hash": h, "id": str(file_index), "priority": "7"})
        if info.get("state") in ("pausedDL", "stoppedDL"):
            await self._req("POST", "torrents/resume", data={"hashes": h})


    async def set_file_priority(self, h: str, file_index: int, prio: int):
        await self._req("POST", "torrents/filePrio", data={"hash": h, "id": str(file_index), "priority": str(prio)})


class ArrQueue:
    """Maps qBittorrent hashes to nice titles/posters from the Sonarr and Radarr queues."""

    def __init__(self, radarr: tuple[str, str], sonarr: tuple[str, str]):
        self.radarr = radarr
        self.sonarr = sonarr
        self._cache: dict[str, dict] = {}
        self._fetched = 0.0
        self._lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None

    async def start(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))

    async def close(self):
        if self._session:
            await self._session.close()

    @staticmethod
    def _poster(images) -> str | None:
        for img in images or []:
            if img.get("coverType") == "poster":
                return img.get("remoteUrl") or img.get("url")
        return None

    async def _get(self, base: str, key: str, path: str):
        async with self._session.get(f"{base}{path}", headers={"X-Api-Key": key}) as r:
            r.raise_for_status()
            return await r.json()

    async def lookup(self) -> dict[str, dict]:
        async with self._lock:
            if time.monotonic() - self._fetched < 10:
                return self._cache
            out: dict[str, dict] = {}
            if self.radarr[0] and self.radarr[1]:
                try:
                    q = await self._get(*self.radarr, "/api/v3/queue?pageSize=500&includeMovie=true")
                    for rec in q.get("records", []):
                        h = (rec.get("downloadId") or "").lower()
                        m = rec.get("movie") or {}
                        if h:
                            out[h] = {
                                "kind": "movie",
                                "title": m.get("title") or rec.get("title"),
                                "subtitle": str(m.get("year") or ""),
                                "poster": self._poster(m.get("images")),
                            }
                except Exception as e:  # noqa: BLE001
                    log.warning("radarr queue failed: %s", e)
            if self.sonarr[0] and self.sonarr[1]:
                try:
                    q = await self._get(
                        *self.sonarr, "/api/v3/queue?pageSize=500&includeSeries=true&includeEpisode=true"
                    )
                    for rec in q.get("records", []):
                        h = (rec.get("downloadId") or "").lower()
                        if not h:
                            continue
                        s = rec.get("series") or {}
                        ep = rec.get("episode") or {}
                        entry = out.setdefault(h, {
                            "kind": "episode",
                            "title": s.get("title") or rec.get("title"),
                            "poster": self._poster(s.get("images")),
                            "episodes": [],
                        })
                        if ep:
                            entry["episodes"].append((ep.get("seasonNumber", 0), ep.get("episodeNumber", 0)))
                    for entry in out.values():
                        eps = sorted(set(entry.pop("episodes", []) or []))
                        if eps and entry["kind"] == "episode":
                            if len(eps) == 1:
                                entry["subtitle"] = "S%02dE%02d" % eps[0]
                            else:
                                seasons = sorted({s for s, _ in eps})
                                entry["subtitle"] = (
                                    f"Season {seasons[0]} · {len(eps)} episodes" if len(seasons) == 1
                                    else f"{len(eps)} episodes"
                                )
                except Exception as e:  # noqa: BLE001
                    log.warning("sonarr queue failed: %s", e)
            self._cache = out
            self._fetched = time.monotonic()
            return out
