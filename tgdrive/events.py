"""In-process pub/sub fanned out to browser WebSocket clients."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

log = logging.getLogger(__name__)


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, type_: str, data: Any = None) -> None:
        msg = {"type": type_, "data": data, "ts": time.time()}
        for q in list(self._subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # Slow client: drop it rather than grow memory without bound.
                log.warning("Dropping slow event subscriber")
                self._subscribers.discard(q)


bus = EventBus()
