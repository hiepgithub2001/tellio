"""A job row, and the four ways a handler can end."""

from dataclasses import dataclass, field

PENDING, RUNNING, DONE, FAILED = "pending", "running", "done", "failed"
STATUSES = (PENDING, RUNNING, DONE, FAILED)


@dataclass
class Job:
    id: int
    kind: str
    payload: dict
    status: str = PENDING
    priority: int = 0
    run_after: float = 0
    depends_on: list[int] = field(default_factory=list)
    attempts: int = 0
    pid: int | None = None
    checkpoint: dict = field(default_factory=dict)  # what the handler already finished
    blocked_reason: str | None = None
    last_error: str | None = None
    key: str | None = None
    started_at: float | None = None
    created_at: float = 0
    updated_at: float = 0


@dataclass
class Done:
    pass


@dataclass
class Retry:
    """Try this job again after `after` (a unix time)."""
    after: float
    reason: str


@dataclass
class Cooldown:
    """This job and every other job of its kind wait until `after` (the YouTube quota)."""
    after: float
    reason: str


@dataclass
class Fatal:
    """Never again until a person runs `tellio jobs retry`."""
    reason: str


Outcome = Done | Retry | Cooldown | Fatal
