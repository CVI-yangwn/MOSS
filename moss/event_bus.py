"""In-process event bus for MOSS session and fleet notifications."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from typing import Any


class EventBus:
    def __init__(self, max_recent: int = 500):
        self.max_recent = max_recent
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_recent)
        self._subscribers: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()

    async def publish(self, event: dict[str, Any], *, record: bool = True) -> dict[str, Any]:
        """Fan an event out. ``record=False`` keeps it out of the replay buffer (transient signals)."""
        item = dict(event)
        item.setdefault("id", uuid.uuid4().hex)
        item.setdefault("timestamp", time.time())
        item.setdefault("type", "event")
        async with self._lock:
            if record:
                self._recent.append(item)
            subscribers = list(self._subscribers)
        for queue in subscribers:
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(item)
                except asyncio.QueueFull:
                    pass
        return item

    async def recent(self, since: float = 0.0, limit: int = 200) -> list[dict[str, Any]]:
        async with self._lock:
            items = [event for event in self._recent if float(event.get("timestamp") or 0.0) > since]
        return items[-max(0, limit):]

    async def subscribe(self, *, replay_since: float = 0.0, max_queue: int = 200) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue)
        async with self._lock:
            replay = [event for event in self._recent if float(event.get("timestamp") or 0.0) > replay_since]
            self._subscribers.add(queue)
        for event in replay[-max_queue:]:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                break
        return queue

    async def unsubscribe(self, queue: asyncio.Queue) -> None:
        async with self._lock:
            self._subscribers.discard(queue)


event_bus = EventBus()
