"""Small in-process rate limiting helpers shared by the bot and the web server."""
from __future__ import annotations

import time
from collections import deque
from typing import Any


class SlidingWindow:
    """At most ``limit`` events per ``window`` seconds per key."""

    def __init__(self, limit: int, window: float = 60.0, *, max_keys: int = 50_000) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._events: dict[Any, deque[float]] = {}

    def allow(self, key: Any, *, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        events = self._events.setdefault(key, deque())
        while events and now - events[0] > self.window:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(now)
        if len(self._events) > self.max_keys:  # bound memory under abuse
            self._events = {k: v for k, v in self._events.items() if v and now - v[-1] <= self.window}
        return True


class Concurrency:
    """Counts concurrent operations per key; ``acquire`` fails above ``limit``."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._active: dict[Any, int] = {}

    def acquire(self, key: Any) -> bool:
        if self._active.get(key, 0) >= self.limit:
            return False
        self._active[key] = self._active.get(key, 0) + 1
        return True

    def release(self, key: Any) -> None:
        left = self._active.get(key, 0) - 1
        if left > 0:
            self._active[key] = left
        else:
            self._active.pop(key, None)
