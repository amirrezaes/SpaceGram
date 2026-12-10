"""Browse and extract entries of zip/7z/rar/tar archives stored in Telegram (libarchive)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import libarchive

from .files import FileService

CACHE_TTL = 15 * 60
MAX_ARCHIVE = 2_000_000_000


class ArchiveService:
    def __init__(self, files: FileService, staging: Path):
        self.files = files
        self.dir = staging / "archives"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}

    async def _local(self, folder_id: int, message_id: int) -> Path:
        path = self.dir / f"{folder_id}_{message_id}"
        async with self._locks.setdefault((folder_id, message_id), asyncio.Lock()):
            if not path.exists():
                row = await self.files.get(folder_id, message_id)
                if row["size"] > MAX_ARCHIVE:
                    raise ValueError("Archive is too large to browse")
                await self.files.download_to(folder_id, message_id, path)
            path.touch()
        self._cleanup()
        return path

    def _cleanup(self) -> None:
        cutoff = time.time() - CACHE_TTL
        for p in self.dir.iterdir():
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)

    async def list(self, folder_id: int, message_id: int) -> list[dict]:
        path = await self._local(folder_id, message_id)

        def read() -> list[dict]:
            out = []
            with libarchive.file_reader(str(path)) as archive:
                for entry in archive:
                    out.append({"path": entry.pathname, "size": entry.size or 0, "is_dir": entry.isdir,
                                "mtime": int(entry.mtime or 0)})
                    if len(out) >= 20_000:
                        break
            return out
        return await asyncio.to_thread(read)

    async def extract(self, folder_id: int, message_id: int, entry_path: str, limit: int = 512 << 20) -> bytes:
        path = await self._local(folder_id, message_id)

        def read() -> bytes:
            with libarchive.file_reader(str(path)) as archive:
                for entry in archive:
                    if entry.pathname == entry_path and entry.isfile:
                        if (entry.size or 0) > limit:
                            raise ValueError("Entry is too large to extract in the browser")
                        return b"".join(entry.get_blocks())
            raise FileNotFoundError(entry_path)
        return await asyncio.to_thread(read)
