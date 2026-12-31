from __future__ import annotations

import threading
import time
from typing import Callable


class MonotonicRateLimiter:
    """Thread-safe monotonic rate limiter with Retry-After backoff support."""

    def __init__(
        self,
        max_rps: float = 4.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_rps <= 0 or max_rps > 4.9:
            raise ValueError("max_rps must be > 0 and <= 4.9")
        self._min_interval = 1.0 / max_rps
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._next_allowed = 0.0
        self._retry_after_until = 0.0

    def set_retry_after(self, delay_seconds: float) -> None:
        if delay_seconds <= 0:
            return
        with self._lock:
            target = self._monotonic() + delay_seconds
            if target > self._retry_after_until:
                self._retry_after_until = target

    def acquire(self) -> float:
        """Block until a request slot is available. Returns monotonic timestamp of slot."""
        while True:
            with self._lock:
                now = self._monotonic()
                earliest = max(self._next_allowed, self._retry_after_until)
                if now >= earliest:
                    self._next_allowed = now + self._min_interval
                    return now
                wait_for = earliest - now
            self._sleep(min(wait_for, 0.5))
