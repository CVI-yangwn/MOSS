"""Per-session trajectory recorder — async, non-blocking."""

import asyncio
import logging
import time

from .signals import SignalDetector
from .store import append_event

log = logging.getLogger("moss.experience")
_MAX_CONTENT = 2000


class TrajectoryRecorder:
    def __init__(self, session_id: str, cwd: str = ""):
        self.session_id = session_id
        self.cwd = cwd
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._task: asyncio.Task | None = None
        self._detector = SignalDetector()

    def start(self):
        if not self._task:
            self._task = asyncio.create_task(self._writer())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def record_user_message(self, message: str):
        self._enqueue({"dir": "user", "type": "message", "content": message[:_MAX_CONTENT]})

    def record_assistant_event(self, event: dict):
        content = event.get("content", "") or event.get("message", "")
        if isinstance(content, dict):
            content = str(content)
        self._enqueue({"dir": "assistant", "type": event.get("type", "chunk"), "content": str(content)[:_MAX_CONTENT]})

    def record_cancel(self):
        self._enqueue({"dir": "user", "type": "cancel", "content": ""})

    def _enqueue(self, event: dict):
        event["ts"] = time.time()
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            pass

    async def _writer(self):
        try:
            while True:
                event = await self._queue.get()
                try:
                    append_event(self.session_id, event)
                    signals = self._detector.ingest(event)
                    for sig in signals:
                        append_event(self.session_id, {"dir": "system", "type": "signal", "signal": sig})
                except Exception as e:
                    log.debug("recorder write error: %s", e)
        except asyncio.CancelledError:
            while not self._queue.empty():
                try:
                    event = self._queue.get_nowait()
                    append_event(self.session_id, event)
                except Exception:
                    break
