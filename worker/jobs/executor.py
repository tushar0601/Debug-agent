"""Local simulation only. No repository access, model calls or test execution."""

from collections.abc import Generator
from dataclasses import dataclass
from time import monotonic, sleep
from uuid import UUID

from worker.jobs.cancellation import Deadline


@dataclass(frozen=True)
class StepResult:
    name: str
    summary: str
    duration_ms: int
    failed: bool = False


def simulate(job_id: UUID, *, fail_at: int | None = None,
             deadline: Deadline | None = None) -> Generator[StepResult, None, None]:
    """Yield one observable result at a time. Only tests supply fail_at."""
    for number, stage in enumerate(("preparation", "investigation", "verification"), start=1):
        start = monotonic()
        wait = min(1, deadline.remaining()) if deadline else 1
        if wait <= 0:
            return
        sleep(wait)
        if deadline and deadline.expired():
            return
        failed = number == fail_at
        outcome = "failed" if failed else "completed"
        yield StepResult(
            name=f"simulate_{stage}",
            summary=f"Simulated {stage} {outcome}.",
            duration_ms=int((monotonic() - start) * 1000),
            failed=failed,
        )
        if failed:
            return
