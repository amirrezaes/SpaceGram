"""Service container and background lifecycle."""

from __future__ import annotations

import asyncio
import logging
import time

from .archives import ArchiveService
from .bandwidth import Bandwidth
from .config import Settings
from .crypto.vault import Vault
from .db import Database
from .events import bus
from .files import FileService
from .inventory import Inventory
from .security import Auth
from .sharing import ShareService
from .sync.engine import SyncEngine
from .telegram.service import TelegramService
from .transfers import TransferManager

log = logging.getLogger(__name__)

DEFAULT_PREFS = {
    "trash_days": 7,
    "default_protection": "standard",   # standard|vault
    "video_mode": "media",              # media|file
    "url_allow_private": False,
    "auto_lock_minutes": 30,            # 0 = never
}


class Core:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.ensure_dirs()
        self.db = Database(settings.db_path)
        self.auth = Auth(settings, self.db)
        self.vault = Vault(settings.vault_path)
        self.bandwidth = Bandwidth(self.db)
        self.tg = TelegramService(settings, self.db)
        self.inventory = Inventory(self.db, self.tg)
        self.files = FileService(settings, self.db, self.tg, self.inventory, self.vault, self.bandwidth)
        self.transfers = TransferManager(settings, self.db, self.tg, self.files)
        self.sync = SyncEngine(settings, self.db, self.tg, self.inventory, self.files)
        self.shares = ShareService(self.db, self.files, lambda: self.auth.secret)
        self.archives = ArchiveService(self.files, settings.staging_dir)
        self._tasks: list[asyncio.Task] = []
        self.started_at = time.time()

    async def start(self) -> None:
        await self.db.connect()
        await self.auth.load()
        await self.bandwidth.load()
        for p in self.settings.staging_dir.glob("webdav-*"):
            p.unlink(missing_ok=True)
        self.inventory.start()
        await self.transfers.start()
        self.sync.start()
        self._tasks += [asyncio.create_task(self._housekeeping()), asyncio.create_task(self.tg.start())]
        log.info("Telegram Drive server started")

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await self.sync.stop()
        await self.transfers.stop()
        await self.inventory.stop()
        await self.bandwidth.flush()
        await self.tg.stop()
        await self.db.close()

    async def prefs(self) -> dict:
        out = dict(DEFAULT_PREFS)
        for k in DEFAULT_PREFS:
            v = await self.db.get(f"settings.{k}")
            if v is not None:
                out[k] = v
        return out

    async def set_prefs(self, values: dict) -> dict:
        for k, v in values.items():
            if k in DEFAULT_PREFS and v is not None:
                await self.db.set(f"settings.{k}", v)
        return await self.prefs()

    async def activity(self, category: str, message: str, level: str = "info", detail: str | None = None) -> None:
        await self.db.execute("INSERT INTO activity(ts, level, category, message, detail) VALUES(?,?,?,?,?)",
                              (int(time.time()), level, category, message, detail))
        await self.db.execute("DELETE FROM activity WHERE id < (SELECT MAX(id) - 5000 FROM activity)")

    async def on_vault_unlocked(self) -> None:
        bus.publish("vault", self.vault.status())
        self.transfers.wake()
        self.sync.trigger()
        asyncio.create_task(self.files.identify_encrypted(budget_s=300))

    def on_vault_locked(self) -> None:
        self.files.forget_decrypted()
        bus.publish("vault", self.vault.status())
        bus.publish("files.changed", {"folder_id": None})

    async def _housekeeping(self) -> None:
        last_trash = 0.0
        while True:
            await asyncio.sleep(30)
            try:
                prefs = await self.prefs()
                minutes = int(prefs["auto_lock_minutes"] or 0)
                if self.vault.unlocked and minutes and time.monotonic() - self.vault.last_activity > minutes * 60:
                    self.vault.lock()
                    self.on_vault_locked()
                    await self.activity("vault", "Vault auto-locked after inactivity")
                if self.tg.ready and time.time() - last_trash > 600:
                    last_trash = time.time()
                    n = await self.files.purge_due_trash()
                    if n:
                        await self.activity("trash", f"Permanently deleted {n} file(s) from trash")
                cutoff = time.time() - 2 * 86400
                for p in self.settings.staging_dir.glob("url-*"):
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Housekeeping failed")
