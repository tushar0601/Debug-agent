"""Cooperative execution deadline, independent of wall-clock adjustments."""

from time import monotonic


class Deadline:
    def __init__(self, seconds: int):
        self.end = monotonic() + seconds

    def remaining(self) -> float:
        return max(0.0, self.end - monotonic())

    def expired(self) -> bool:
        return self.remaining() == 0
