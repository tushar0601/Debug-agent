"""Execution of one claimed job. The issue description is never a command."""

import logging
import re
from collections.abc import Callable, Generator
from dataclasses import dataclass
from time import monotonic, sleep
from uuid import UUID

from shared.enums import JobFailure
from shared.repositories.job_repository import JobRepository
from worker.jobs.cancellation import Deadline, JobInterrupted
from worker.sandbox.docker_manager import SandboxError, sandbox
from worker.sandbox.patch_manager import PatchError, generate_patch
from worker.sandbox.repository_manager import PreparationError, prepare_repository
from worker.sandbox.workspace_manager import WorkspaceError

logger = logging.getLogger(__name__)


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


@dataclass
class Outcome:
    summary: str | None = None
    failure: JobFailure | None = None


def _failure(error: Exception) -> JobFailure:
    # Never forward exception text, raw Git stderr, repository output or host paths.
    if isinstance(error, PatchError):
        return JobFailure.PATCH
    if isinstance(error, (PreparationError, WorkspaceError, SandboxError)):
        message = str(error)
        if "size limit" in message:
            return JobFailure.SIZE
        if "cleanup" in message.lower():
            return JobFailure.CLEANUP
        if isinstance(error, PreparationError):
            return {
                "Repository or branch is not approved": JobFailure.NOT_APPROVED,
                "Branch no longer matches the reviewed commit": JobFailure.PIN,
                "Repository preparation timed out": JobFailure.CLONE_TIMEOUT,
                "Unable to retrieve the repository or branch": JobFailure.REPOSITORY,
            }.get(message, JobFailure.FILES)
        if isinstance(error, SandboxError):
            return {"Docker daemon unavailable": JobFailure.DAEMON,
                    "Sandbox image unavailable": JobFailure.IMAGE}.get(message, JobFailure.SANDBOX)
        return JobFailure.FILES
    return JobFailure.EXECUTION


def _test_evidence(result) -> dict:
    evidence = {"exit_code": result.exit_code, "timed_out": result.timed_out,
                "truncated": result.truncated, "duration_ms": int(result.duration_seconds * 1000)}
    # Counts are reported by the reviewed fixture. Never infer success from its text.
    if not result.truncated and result.stdout.strip():
        last = result.stdout.strip().splitlines()[-1]
        for count, status in re.findall(rb"\b(\d{1,9}) (passed|failed|skipped|errors?)\b", last):
            key = status.decode("ascii")
            evidence["errors" if key == "error" else key] = int(count)
    return evidence


def execute_repository(factory, settings, job_id: UUID, worker_id: str, deadline: Deadline,
                       report: Callable[[StepResult], None]) -> Outcome:
    """One reviewed checkout and one sandbox. Database writes are independently fenced."""
    current = "clone_repository"
    started = monotonic()
    outcome = Outcome()

    def advance(next_stage: str, failure: JobFailure | None = None):
        nonlocal current, started
        deadline.check()
        if deadline.expired():
            raise JobInterrupted
        report(StepResult(current, failure.value if failure else "Completed",
                          int((monotonic() - started) * 1000), failure is not None))
        current, started = next_stage, monotonic()
        if failure:
            outcome.failure = failure
            raise JobInterrupted

    def tests(active, *, demo: bool):
        result = active.run_pytest()
        deadline.check()
        if deadline.expired():
            raise JobInterrupted
        with factory.begin() as session:
            if not JobRepository(session).record_tests(job_id, worker_id, _test_evidence(result)):
                raise JobInterrupted
        if result.timed_out:
            advance("cleanup", JobFailure.COMMAND_TIMEOUT)
        if result.error:
            advance("cleanup", JobFailure.DEPENDENCY)
        if result.exit_code == 1 and demo:
            return True
        if result.exit_code != 0:
            advance("cleanup", JobFailure.TESTS)
        return False

    cleanup_failed = False
    try:
        with prepare_repository(factory, settings, job_id, worker_id, deadline,
                                on_clone=lambda: advance("prepare_repository")) as job:
            advance("create_sandbox")
            # Check the pinned export before the first test can create or replace files.
            demo = all((job.repository / name).is_file()
                       for name in ("calculator.py", "test_math.py", "demo_edit.py"))
            with sandbox(factory, settings, job_id, worker_id, job, deadline=deadline) as active:
                advance("run_tests")
                edited = tests(active, demo=demo)
                if edited:
                    advance("demo_edit")
                    edit = active.calculator_demo()
                    if edit.timed_out:
                        advance("cleanup", JobFailure.COMMAND_TIMEOUT)
                    if edit.exit_code != 0:
                        advance("cleanup", JobFailure.TESTS)
                    advance("verify_tests")
                    tests(active, demo=False)
                advance("generate_patch")
            # All writers must have been removed before inspecting the export.
            patch = generate_patch(job, settings, job.commit_sha, {"calculator.py"} if edited else set(),
                                   deadline)
            if edited and not patch:
                raise PatchError("Expected a demonstration patch")
            deadline.check()
            if deadline.expired():
                raise JobInterrupted
            if patch:
                with factory.begin() as session:
                    if not JobRepository(session).record_patch(job_id, worker_id, job.commit_sha, patch):
                        raise JobInterrupted
            advance("cleanup")
            outcome.summary = ("Tests passed after the predefined calculator edit." if edited else
                               "Repository tests passed. No source change was required.")
    except JobInterrupted:
        # The locked finalizer resolves cancellation and the overall deadline.
        if not outcome.failure:
            outcome.failure = JobFailure.EXECUTION
    except Exception as exc:
        outcome.failure = _failure(exc)
        cleanup_failed = outcome.failure == JobFailure.CLEANUP or current == "cleanup"
        if cleanup_failed:
            logger.error("Resource cleanup needs reconciliation for job %s", job_id)
        elif not deadline.interrupted.is_set() and not deadline.expired():
            report(StepResult(current, outcome.failure.value, int((monotonic() - started) * 1000), True))
    finally:
        if not deadline.interrupted.is_set() and not deadline.expired():
            report(StepResult("cleanup", "Cleanup failed" if cleanup_failed else "Cleanup completed",
                              int((monotonic() - started) * 1000), cleanup_failed))
    return outcome
