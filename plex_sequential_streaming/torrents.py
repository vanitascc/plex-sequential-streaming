"""Knows which bytes of a file inside a torrent are on disk, and where that file lives."""
import asyncio
import os
import re
import time
from dataclasses import dataclass

from .clients import Qbit
from .config import Config

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg"}
PIECE_DONE = 2


@dataclass
class FileLayout:
    index: int
    name: str           # path relative to the torrent's save dir, as qBittorrent reports it
    size: int
    offset: int         # byte offset of this file inside the torrent's piece space
    piece_size: int


class TorrentState:
    """Caches qBittorrent data so many concurrent readers don't hammer its API."""

    PIECES_TTL = 1.0
    LAYOUT_TTL = 30.0
    INFO_TTL = 2.0

    def __init__(self, cfg: Config, qbit: Qbit):
        self.cfg = cfg
        self.qbit = qbit
        self._pieces: dict[str, tuple[float, list[int]]] = {}
        self._layout: dict[str, tuple[float, dict[int, FileLayout], list[dict]]] = {}
        self._info: tuple[float, dict[str, dict]] = (0.0, {})
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def all_info(self) -> dict[str, dict]:
        async with self._lock("info"):
            ts, data = self._info
            if time.monotonic() - ts > self.INFO_TTL:
                data = {t["hash"].lower(): t for t in await self.qbit.torrents()}
                self._info = (time.monotonic(), data)
            return data

    async def info(self, h: str) -> dict | None:
        return (await self.all_info()).get(h.lower())

    async def layout(self, h: str) -> tuple[dict[int, FileLayout], list[dict]]:
        """File layout (offsets inside the piece space) plus the raw qBittorrent file list."""
        async with self._lock("layout:" + h):
            cached = self._layout.get(h)
            if cached and time.monotonic() - cached[0] < self.LAYOUT_TTL:
                return cached[1], cached[2]
            files, props = await asyncio.gather(self.qbit.files(h), self.qbit.properties(h))
            ps = int(props["piece_size"])
            files = sorted(files, key=lambda f: f.get("index", 0))
            out: dict[int, FileLayout] = {}
            running = 0
            for i, f in enumerate(files):
                idx = f.get("index", i)
                size = int(f["size"])
                offset = running
                # Hybrid/v2 torrents pad every file to a piece boundary, and qBittorrent hides
                # the pad files. If the running sum disagrees with piece_range, trust piece_range.
                pr = f.get("piece_range") or [offset // ps, (offset + max(size, 1) - 1) // ps]
                if offset // ps != pr[0]:
                    offset = pr[0] * ps
                out[idx] = FileLayout(idx, f["name"], size, offset, ps)
                running = offset + size
            self._layout[h] = (time.monotonic(), out, files)
            return out, files

    async def pieces(self, h: str) -> list[int]:
        async with self._lock("pieces:" + h):
            cached = self._pieces.get(h)
            if cached and time.monotonic() - cached[0] < self.PIECES_TTL:
                return cached[1]
            ps = await self.qbit.piece_states(h)
            self._pieces[h] = (time.monotonic(), ps)
            return ps

    async def file(self, h: str, idx: int) -> FileLayout:
        layout, _ = await self.layout(h)
        if idx not in layout:
            raise KeyError(f"file {idx} not in torrent")
        return layout[idx]

    async def available_from(self, h: str, idx: int, pos: int) -> int:
        """How many contiguous bytes, starting at `pos` in the file, are downloaded and verified."""
        fl = await self.file(h, idx)
        if pos >= fl.size:
            return 0
        info = await self.info(h)
        if info and info.get("progress", 0) >= 1.0:
            return fl.size - pos
        states = await self.pieces(h)
        ps = fl.piece_size
        start = fl.offset + pos
        k = start // ps
        last_piece = (fl.offset + fl.size - 1) // ps
        while k <= last_piece and k < len(states) and states[k] == PIECE_DONE:
            k += 1
        good_until = min(k * ps, fl.offset + fl.size)
        return max(0, good_until - start)

    async def file_map(self, h: str, idx: int, buckets: int = 200) -> list[int]:
        """Coarse 0/1 availability map of one file, for drawing the progress bar."""
        fl = await self.file(h, idx)
        info = await self.info(h)
        if info and info.get("progress", 0) >= 1.0:
            return [1] * buckets
        states = await self.pieces(h)
        ps = fl.piece_size
        first = fl.offset // ps
        last = (fl.offset + fl.size - 1) // ps
        n = last - first + 1
        out = []
        for b in range(buckets):
            a = first + (b * n) // buckets
            z = max(a + 1, first + ((b + 1) * n) // buckets)
            seg = states[a:z]
            out.append(1 if seg and all(s == PIECE_DONE for s in seg) else 0)
        return out

    async def wait_available(self, h: str, idx: int, pos: int, timeout: float) -> int:
        """Block until at least one byte at `pos` is available (or timeout). Returns bytes available."""
        deadline = time.monotonic() + timeout
        while True:
            n = await self.available_from(h, idx, pos)
            if n > 0 or time.monotonic() >= deadline:
                return n
            await asyncio.sleep(1.0)

    async def host_path(self, h: str, idx: int) -> str | None:
        """Where the file currently lives on the host (it moves from temp/ to the save dir on completion)."""
        info = await self.info(h)
        fl = await self.file(h, idx)
        if not info:
            return None
        cands = []
        cp = info.get("content_path") or ""
        if cp:
            # Single-file torrent: content_path is the file. Multi-file: it's the root folder.
            parts = fl.name.split("/")
            if len(parts) == 1:
                cands.append(os.path.join(os.path.dirname(cp), fl.name) if os.path.basename(cp) == fl.name
                             else os.path.join(cp, fl.name))
            else:
                cands.append(os.path.join(os.path.dirname(cp), fl.name))
        for base in (info.get("download_path"), info.get("save_path")):
            if base:
                cands.append(os.path.join(base, fl.name))
        for c in cands:
            hp = self.cfg.map_path(c)
            if os.path.isfile(hp):
                return hp
        return None

    def invalidate(self, h: str):
        self._pieces.pop(h, None)
        self._layout.pop(h, None)
        self._info = (0.0, self._info[1])


def is_video(name: str) -> bool:
    base = os.path.basename(name.lower())
    if re.search(r"(^|[ ._-])sample([ ._-]|$)", base):
        return False  # skip "sample.mkv"-style teaser files
    return os.path.splitext(base)[1] in VIDEO_EXT
