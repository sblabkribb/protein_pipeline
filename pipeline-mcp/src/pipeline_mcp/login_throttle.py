"""Slow down password guessing on the local login."""

from __future__ import annotations

from collections import deque
import threading
import time

WINDOW_S = 300
MAX_PER_ACCOUNT = 5
MAX_PER_CLIENT = 30
_MAX_KEYS = 10_000


class LoginThrottle:
    """Counts failures per (client, account) and per client.

    The account count is kept per client so that someone else's failures cannot
    lock the real owner out.
    """

    def __init__(self, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, ...], deque[float]] = {}

    @staticmethod
    def _keys(client: str, username: str) -> list[tuple[tuple[str, ...], int]]:
        return [
            (("account", client, username[:128].lower()), MAX_PER_ACCOUNT),
            (("client", client), MAX_PER_CLIENT),
        ]

    def retry_after(self, client: str, username: str) -> int:
        """Seconds to wait, or 0 when an attempt is allowed."""
        now = self._clock()
        wait = 0.0
        with self._lock:
            for key, limit in self._keys(client, username):
                hits = self._failures.get(key)
                if not hits:
                    continue
                while hits and hits[0] <= now - WINDOW_S:
                    hits.popleft()
                if len(hits) >= limit:
                    wait = max(wait, hits[0] + WINDOW_S - now)
        return int(wait) + 1 if wait > 0 else 0

    def failed(self, client: str, username: str) -> None:
        now = self._clock()
        with self._lock:
            if len(self._failures) > _MAX_KEYS:
                self._failures = {
                    key: hits
                    for key, hits in self._failures.items()
                    if hits and hits[-1] > now - WINDOW_S
                }
            for key, limit in self._keys(client, username):
                self._failures.setdefault(key, deque(maxlen=limit)).append(now)

    def succeeded(self, client: str, username: str) -> None:
        with self._lock:
            self._failures.pop(self._keys(client, username)[0][0], None)
