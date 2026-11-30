"""TTL cache that refreshes in the background and keeps the last good value."""

from __future__ import annotations

import logging
import threading
import time
from typing import Generic, TypeVar

log = logging.getLogger(__name__)


T = TypeVar("T")


class BackgroundCache(Generic[T]):
    # Failures negative-cache for a shorter window than a good lookup, so an
    # outage is retried soon without a lookup per status call.
    _FAILURE_TTL_CAP = 60.0

    def __init__(self, name: str, ttl: float) -> None:
        self._name = name
        self._ttl = ttl
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._value: T | None = None
        self._fetched_at: float | None = None
        self._last_fetch_ok = False
        self._refreshing = False

    def _load(self) -> T:
        raise NotImplementedError

    def _fresh_locked(self, now: float) -> bool:
        if self._fetched_at is None:
            return False
        ttl = self._ttl if self._last_fetch_ok else min(self._ttl, self._FAILURE_TTL_CAP)
        return now - self._fetched_at < ttl

    def get(self) -> T | None:
        """Refresh synchronously, preserving the last good value."""
        with self._refresh_lock:
            with self._lock:
                if self._fresh_locked(time.monotonic()):
                    return self._value
            try:
                value = self._load()
            except Exception as exc:
                log.warning("Lookup of %s failed: %s", self._name, exc)
                with self._lock:
                    self._fetched_at = time.monotonic()
                    self._last_fetch_ok = False
                    return self._value
            with self._lock:
                self._fetched_at = time.monotonic()
                self._last_fetch_ok = True
                self._value = value
                return value

    def _background_refresh(self) -> None:
        try:
            self.get()
        finally:
            with self._lock:
                self._refreshing = False

    def get_cached(self) -> T | None:
        """Return immediately and start at most one refresh when stale."""
        with self._lock:
            if self._fresh_locked(time.monotonic()):
                return self._value
            value = self._value
            start = not self._refreshing
            self._refreshing = True
        if start:
            worker = threading.Thread(
                target=self._background_refresh,
                name="dvw-cache-refresh",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                with self._lock:
                    self._refreshing = False
                log.warning("Refresh worker for %s could not start", self._name)
        return value

    @property
    def refresh_in_progress(self) -> bool:
        with self._lock:
            return self._refreshing
