"""Persisted enum values shared by the API and worker."""

from enum import Enum


class UserRole(str, Enum):
    ADMIN = "ADMIN"
    USER = "USER"


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


class AgentStepStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class JobFailure(str, Enum):
    """Only these fixed diagnostics may cross the job API boundary."""

    REPOSITORY = "Could not retrieve the repository or branch."
    NOT_APPROVED = "Repository or branch is not approved."
    PIN = "Branch no longer matches the reviewed commit."
    CLONE_TIMEOUT = "Repository preparation timed out."
    SIZE = "Repository or workspace size limit exceeded."
    FILES = "Repository contains unsupported files or paths."
    DAEMON = "Docker daemon unavailable."
    IMAGE = "Sandbox image unavailable."
    SANDBOX = "Sandbox initialization or execution failed."
    DEPENDENCY = "A required Python module is unavailable in the sandbox."
    COMMAND_TIMEOUT = "Sandbox command timed out."
    TESTS = "Repository tests did not pass."
    PATCH = "Could not generate a verified patch."
    CLEANUP = "Sandbox cleanup needs recovery."
    RECOVERED = "Worker heartbeat expired"
    EXECUTION = "Job execution failed"
