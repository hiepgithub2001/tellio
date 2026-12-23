"""Jobs in SQLite. The file holds upload session links, so only its owner can read it."""

import json
import os
import sqlite3
from pathlib import Path

from .clock import now
from .job import DONE, FAILED, PENDING, RUNNING, STATUSES, Cooldown, Done, Fatal, Job, Retry

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    key TEXT UNIQUE,
    payload TEXT NOT NULL CHECK(json_valid(payload)),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'running', 'done', 'failed')),
    priority INTEGER NOT NULL DEFAULT 1,
    run_after REAL NOT NULL DEFAULT 0,
    depends_on TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(depends_on)),
    attempts INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,
    started_at REAL,
    checkpoint TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(checkpoint)),
    blocked_reason TEXT,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status_kind ON jobs(status, kind);
"""


class JobStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self.path.chmod(0o600)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        # The default rollback journal, not WAL: the file backup copies this folder as files,
        # and WAL side files that come and go break its snapshots.
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @staticmethod
    def _job(row) -> Job:
        data = dict(row)
        for key in ("payload", "depends_on", "checkpoint"):
            data[key] = json.loads(data[key])
        return Job(**data)

    def add(self, kind, payload, *, priority=1, depends_on=(), key=None, checkpoint=None,
            status=PENDING, attempts=0, run_after=0, last_error=None) -> tuple[int, bool]:
        """Insert a system job (default priority 1); manual callers pass 0 or their chosen priority.
        Returns (id, True). A job with the same key already there: (its id, False)."""
        if not isinstance(payload, dict):
            raise ValueError("A payload is a JSON object.")
        if status not in STATUSES or status == RUNNING:
            raise ValueError(f"A new job cannot be {status!r}.")
        depends_on = [int(d) for d in depends_on]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if key is not None:
                row = self.db.execute("SELECT id FROM jobs WHERE key=?", (key,)).fetchone()
                if row:
                    self.db.execute("COMMIT")
                    return row["id"], False
            missing = [d for d in depends_on
                       if not self.db.execute("SELECT 1 FROM jobs WHERE id=?", (d,)).fetchone()]
            if missing:
                raise ValueError(f"depends_on names jobs that do not exist: {missing}")
            at = now()
            cur = self.db.execute(
                """INSERT INTO jobs (kind, key, payload, status, priority, run_after, depends_on,
                   attempts, checkpoint, last_error, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (kind, key, json.dumps(payload), status, priority, run_after, json.dumps(depends_on),
                 attempts, json.dumps(checkpoint or {}), last_error, at, at))
            self.db.execute("COMMIT")
            return cur.lastrowid, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, job_id) -> Job | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._job(row) if row else None

    def all(self) -> dict[int, Job]:
        return {row["id"]: self._job(row) for row in self.db.execute("SELECT * FROM jobs ORDER BY id")}

    def count_running(self, kind) -> int:
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE kind=? AND status=?",
                               (kind, RUNNING)).fetchone()[0]

    def cooldown_until(self, kind) -> float:
        """The latest Cooldown of a still-pending job of this kind; no separate table."""
        row = self.db.execute("SELECT MAX(run_after) FROM jobs WHERE kind=? AND status=? "
                              "AND last_error LIKE 'cooldown:%'", (kind, PENDING)).fetchone()
        return row[0] or 0

    def claim(self, job_id) -> bool:
        """pending -> running in one transaction; False if it is no longer pending."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute(
                "UPDATE jobs SET status=?, attempts=attempts+1, pid=NULL, started_at=?, "
                "blocked_reason=NULL, updated_at=? WHERE id=? AND status=?",
                (RUNNING, now(), now(), job_id, PENDING))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return cur.rowcount == 1

    def set_pid(self, job_id, pid):
        self.db.execute("UPDATE jobs SET pid=? WHERE id=?", (pid, job_id))

    def block(self, job_id, reason) -> bool:
        """Record why a job did not start; True if the reason changed."""
        cur = self.db.execute("UPDATE jobs SET blocked_reason=? WHERE id=? AND "
                              "blocked_reason IS NOT ?", (reason, job_id, reason))
        return cur.rowcount == 1

    def save_checkpoint(self, job_id, checkpoint: dict):
        self.db.execute("UPDATE jobs SET checkpoint=?, updated_at=? WHERE id=?",
                        (json.dumps(checkpoint), now(), job_id))

    def requeue(self, job_id, error):
        """A running job whose executor died goes back to pending at once."""
        self.db.execute("UPDATE jobs SET status=?, pid=NULL, run_after=0, last_error=?, updated_at=? "
                        "WHERE id=? AND status=?", (PENDING, error, now(), job_id, RUNNING))

    def finish(self, job_id, outcome):
        match outcome:
            case Done():
                values = (DONE, 0, None)
            case Retry(after=after, reason=reason):
                values = (PENDING, after, f"retry: {reason}")
            case Cooldown(after=after, reason=reason):
                values = (PENDING, after, f"cooldown: {reason}")
            case Fatal(reason=reason):
                values = (FAILED, 0, f"fatal: {reason}")
            case _:
                raise TypeError(f"not an Outcome: {outcome!r}")
        status, run_after, error = values
        self.db.execute(
            "UPDATE jobs SET status=?, run_after=?, last_error=?, pid=NULL, blocked_reason=NULL, "
            "updated_at=? WHERE id=?", (status, run_after, error and error[:2000], now(), job_id))

    def change_priority(self, job_id, step):
        """A person moves a waiting job up (step 1) or down (step -1), never below 0; returns the new priority."""
        cur = self.db.execute("UPDATE jobs SET priority=MAX(0, priority+?), updated_at=? WHERE id=? AND status=?",
                              (step, now(), job_id, PENDING))
        if not cur.rowcount:
            raise ValueError(f"Job {job_id} is not waiting; only a pending job's priority can change.")
        return self.get(job_id).priority

    def retry(self, job_id, checkpoint: dict | None = None):
        """A person makes a failed (or waiting) job eligible now."""
        job = self.get(job_id)
        if job is None:
            raise ValueError(f"No job {job_id}.")
        if job.status not in (FAILED, PENDING):
            raise ValueError(f"Job {job_id} is {job.status}; only failed or waiting jobs can be retried.")
        error = f"retried by hand after: {job.last_error}" if job.last_error else None
        cur = self.db.execute(
            "UPDATE jobs SET status=?, run_after=0, blocked_reason=NULL, last_error=?, checkpoint=?, "
            "updated_at=? WHERE id=? AND status IN (?,?)",
            (PENDING, error, json.dumps(job.checkpoint if checkpoint is None else checkpoint), now(), job_id, FAILED, PENDING))
        if not cur.rowcount:
            raise ValueError(f"Job {job_id} is no longer failed or waiting.")
