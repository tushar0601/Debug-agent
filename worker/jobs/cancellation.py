"""Cooperative execution deadline, independent of wall-clock adjustments."""

from threading import Event
from time import monotonic


class JobInterrupted(RuntimeError):
    """A cancellation request or ownership loss stopped work."""


class Deadline:
    def __init__(self, seconds: int):
        self.end = monotonic() + seconds
        self.interrupted = Event()

    def check(self) -> None:
        if self.interrupted.is_set():
            raise JobInterrupted

    def remaining(self) -> float:
        return max(0.0, self.end - monotonic())

    def expired(self) -> bool:
        return self.remaining() == 0
