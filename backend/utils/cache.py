"""A tiny thread-safe in-memory TTL cache."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Callable


class TTLCache:
    def __init__(self, default_ttl: int = 300, max_items: int = 512):
        self.default_ttl = default_ttl
        self.max_items = max_items
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._key_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._key_locks_guard = threading.Lock()

    @contextmanager
    def _key_lock(self, key: str):
        with self._key_locks_guard:
            current = self._key_locks.get(key)
            lock, users = current if current else (threading.Lock(), 0)
            self._key_locks[key] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self._key_locks_guard:
                _, users = self._key_locks[key]
                if users == 1:
                    self._key_locks.pop(key)
                else:
                    self._key_locks[key] = (lock, users - 1)

    def get(self, key: str) -> Any | None:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            expires, value = item
            if expires < time.time():
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        with self._lock:
            if len(self._data) >= self.max_items:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (time.time() + (ttl if ttl is not None else self.default_ttl), value)

    def get_or_set(self, key: str, factory: Callable[[], Any], ttl: int | None = None, bypass: bool = False) -> Any:
        if not bypass:
            hit = self.get(key)
            if hit is not None:
                return hit
        with self._key_lock(key):
            if not bypass:
                hit = self.get(key)
                if hit is not None:
                    return hit
            value = factory()
            self.set(key, value, ttl)
            return value

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


cache = TTLCache()
