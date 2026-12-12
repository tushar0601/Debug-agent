"""Thread-safe, process-local login windows."""

from collections import OrderedDict, deque
from math import ceil
from threading import Lock
from time import monotonic


class LoginRateLimiter:
    def __init__(self, attempts: int, window: int, *, capacity: int = 10_000):
        self.attempts = attempts
        self.window = window
        self.capacity = capacity
        self._clients: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def retry_after(self, address: str) -> int:
        """Reserve an attempt or return the wait in whole seconds."""
        with self._lock:
            now = monotonic()
            cutoff = now - self.window
            # Entries are ordered by last accepted attempt. Never evict a live
            # window to admit a new address, which would reset its quota.
            while self._clients:
                oldest = next(iter(self._clients.values()))
                if oldest[-1] > cutoff:
                    break
                self._clients.popitem(last=False)

            if address not in self._clients and len(self._clients) >= self.capacity:
                return max(1, ceil(oldest[-1] - cutoff))
            hits = self._clients.setdefault(address, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.attempts:
                return max(1, ceil(hits[0] - cutoff))
            hits.append(now)
            self._clients.move_to_end(address)
            return 0
