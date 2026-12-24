from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque

from .settings import get_settings

WINDOW_SECONDS = 60
LOCKOUT_SECONDS = 300


class AuthRateLimiter:
    """Small in-process brute-force guard for a single Fire2API instance."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._blocked_until: dict[tuple[str, str], float] = {}
        self._next_cleanup = 0.0

    def _prune(self, now: float) -> None:
        """Drop clients that never retry, scanning at most once per window under the lock."""
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + WINDOW_SECONDS
        cutoff = now - WINDOW_SECONDS
        for key, failures in list(self._failures.items()):
            if failures[-1] <= cutoff:
                del self._failures[key]
        for key, deadline in list(self._blocked_until.items()):
            if deadline <= now:
                del self._blocked_until[key]

    def retry_after(self, scope: str, remote: str) -> int:
        key = (scope, remote)
        now = time.monotonic()
        with self._lock:
            blocked_until = self._blocked_until.get(key, 0.0)
            if blocked_until <= now:
                self._blocked_until.pop(key, None)
                return 0
            return max(1, math.ceil(blocked_until - now))

    def register_failure(self, scope: str, remote: str) -> int:
        settings = get_settings()
        key = (scope, remote)
        now = time.monotonic()
        cutoff = now - WINDOW_SECONDS
        with self._lock:
            self._prune(now)
            blocked_until = self._blocked_until.get(key, 0.0)
            if blocked_until > now:
                return math.ceil(blocked_until - now)
            failures = self._failures[key]
            while failures and failures[0] <= cutoff:
                failures.popleft()
            failures.append(now)
            if len(failures) < settings.auth_rate_limit_attempts:
                return 0
            del self._failures[key]
            self._blocked_until[key] = now + LOCKOUT_SECONDS
            return LOCKOUT_SECONDS

    def register_success(self, scope: str, remote: str) -> None:
        key = (scope, remote)
        with self._lock:
            self._failures.pop(key, None)
            # A concurrent successful request may have started before the lockout.
            if self._blocked_until.get(key, 0.0) <= time.monotonic():
                self._blocked_until.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()
            self._blocked_until.clear()
            self._next_cleanup = 0.0


auth_rate_limiter = AuthRateLimiter()
