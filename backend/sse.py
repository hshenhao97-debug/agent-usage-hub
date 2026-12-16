"""Thread-safe Server-Sent Events (SSE) broadcaster for live dashboard updates."""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timezone
from typing import Any


class SSEBroadcaster:
    """Allows synchronous background collector threads to fan out live updates to async SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[str]] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            loop = self._loop
            subs = list(self._subscribers)
        if not subs:
            return
        if loop and loop.is_running():
            for q in subs:
                loop.call_soon_threadsafe(self._enqueue, q, msg)
        else:
            for q in subs:
                self._enqueue(q, msg)

    @staticmethod
    def _enqueue(q: asyncio.Queue[str], msg: str) -> None:
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(msg)
            except Exception:
                pass

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @staticmethod
    def heartbeat_frame() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"event: ping\ndata: {json.dumps({'ts': ts})}\n\n"
