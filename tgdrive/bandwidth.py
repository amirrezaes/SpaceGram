"""Transfer accounting (daily usage), optional rate limits and weekly quota."""

from __future__ import annotations

import asyncio
import datetime as dt
import time

from .db import Database


class QuotaExceeded(Exception):
    pass


class _Bucket:
    def __init__(self) -> None:
        self.rate = 0  # bytes/s, 0 = unlimited
        self.tokens = 0.0
        self.stamp = time.monotonic()

    async def take(self, n: int) -> None:
        if self.rate <= 0 or n <= 0:
            return
        now = time.monotonic()
        self.tokens = min(self.rate, self.tokens + (now - self.stamp) * self.rate)
        self.stamp = now
        self.tokens -= n
        if self.tokens < 0:
            await asyncio.sleep(-self.tokens / self.rate)


class Bandwidth:
    def __init__(self, db: Database):
        self.db = db
        self.up = _Bucket()
        self.down = _Bucket()
        self.weekly_limit = 0
        self._pending = [0, 0]
        self._week_used = 0
        self._flush_task: asyncio.Task | None = None

    async def load(self) -> None:
        cfg = await self.db.get("settings.bandwidth", {})
        self.up.rate = int(cfg.get("up_kbs", 0)) * 1024
        self.down.rate = int(cfg.get("down_kbs", 0)) * 1024
        self.weekly_limit = int(cfg.get("weekly_limit_gb", 0)) * 1024 ** 3
        self._week_used = await self._week_total()
        if not self._flush_task:
            self._flush_task = asyncio.create_task(self._flusher())

    async def configure(self, up_kbs: int, down_kbs: int, weekly_limit_gb: int) -> None:
        await self.db.set("settings.bandwidth", {"up_kbs": max(0, up_kbs), "down_kbs": max(0, down_kbs),
                                                 "weekly_limit_gb": max(0, weekly_limit_gb)})
        await self.load()

    async def account(self, up: int = 0, down: int = 0) -> None:
        if self.weekly_limit and self._week_used + up + down > self.weekly_limit:
            raise QuotaExceeded("Weekly bandwidth limit exceeded")
        self._pending[0] += up
        self._pending[1] += down
        self._week_used += up + down
        await self.up.take(up)
        await self.down.take(down)

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(5)
            await self.flush()

    async def flush(self) -> None:
        up, down = self._pending
        if not (up or down):
            return
        self._pending = [0, 0]
        day = dt.datetime.now(dt.timezone.utc).date().isoformat()
        await self.db.execute(
            "INSERT INTO bandwidth(day, up_bytes, down_bytes) VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET "
            "up_bytes=up_bytes+excluded.up_bytes, down_bytes=down_bytes+excluded.down_bytes", (day, up, down))

    async def _week_total(self) -> int:
        today = dt.datetime.now(dt.timezone.utc).date()
        monday = (today - dt.timedelta(days=today.weekday())).isoformat()
        return int(await self.db.scalar("SELECT COALESCE(SUM(up_bytes+down_bytes),0) FROM bandwidth WHERE day>=?",
                                        (monday,)) or 0)

    async def stats(self, days: int = 30) -> dict:
        await self.flush()
        rows = await self.db.fetchall("SELECT * FROM bandwidth ORDER BY day DESC LIMIT ?", (days,))
        cfg = await self.db.get("settings.bandwidth", {})
        return {"days": rows[::-1], "week_used": await self._week_total(), "config": {
            "up_kbs": cfg.get("up_kbs", 0), "down_kbs": cfg.get("down_kbs", 0),
            "weekly_limit_gb": cfg.get("weekly_limit_gb", 0)}}
