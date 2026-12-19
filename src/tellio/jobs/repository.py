"""Local SQLite queue. Transactions serialize claims and prevent overlapping groups."""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from tellio.core.config import QUEUE_DATABASE
from tellio.jobs.models import Status, Task

DEFAULT_DATABASE = QUEUE_DATABASE

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    story TEXT NOT NULL,
    chapters TEXT NOT NULL CHECK(json_valid(chapters) AND json_array_length(chapters) > 0),
    status TEXT NOT NULL CHECK(status IN (
        'PENDING', 'RENDERING', 'RENDER_FAILED', 'RENDERED', 'UPLOADING',
        'UPLOAD_FAILED', 'VIDEO_UPLOADED', 'UPLOADING_METADATA',
        'METADATA_FAILED', 'UPLOADED', 'UPLOAD_REVIEW'
    )),
    priority INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER,
    youtube_id TEXT,
    duration_seconds REAL,
    last_error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    upload_uri TEXT,
    upload_size INTEGER,
    upload_mtime_ns INTEGER,
    UNIQUE(story, chapters)
);
CREATE INDEX IF NOT EXISTS task_status_retry ON tasks(status, next_retry_at);
CREATE INDEX IF NOT EXISTS task_story ON tasks(story, id);
"""


class Repository:
    def __init__(self, path=DEFAULT_DATABASE):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The database stores resumable upload URLs. Keep it private.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def get(self, task_id):
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return Task.from_row(row) if row else None

    def tasks(self, story=None):
        sql = "SELECT * FROM tasks"
        args = ()
        if story:
            sql += " WHERE story=?"
            args = (story,)
        return [Task.from_row(row) for row in self.db.execute(sql + " ORDER BY id", args)]

    def enqueue(self, groups, now=None):
        """Insert groups atomically; repeating the same plan is safe."""
        now = int(time.time()) if now is None else now
        inserted = 0
        with self.transaction():
            for group in groups:
                chapters = tuple(sorted(set(group.chapters)))
                if not chapters or chapters != tuple(group.chapters):
                    raise ValueError("A task needs unique, sorted chapters.")
                existing = self.tasks(group.story)
                same = next((task for task in existing if task.chapters == chapters), None)
                if same:
                    continue
                overlap = next((task for task in existing if set(task.chapters).intersection(chapters)), None)
                if overlap:
                    raise ValueError(f"Chapters overlap with existing task {overlap.id} ({overlap.label}).")
                self.db.execute(
                    """INSERT INTO tasks(story, chapters, status, priority, youtube_id, created_at, updated_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?)""",
                    (group.story, json.dumps(chapters), group.status, group.priority, group.youtube_id, now, now),
                )
                inserted += 1
        return inserted

    def recover(self, worker, now=None, task_id=None):
        """Recover interrupted work while holding its corresponding process lock."""
        now = int(time.time()) if now is None else now
        with self.transaction():
            if worker == "render":
                if task_id is None:
                    raise ValueError("Rendering recovery requires a specific task ID.")
                self.db.execute(
                    """UPDATE tasks SET status='RENDER_FAILED', next_retry_at=?, updated_at=?,
                       last_error='Rendering interrupted; continue from saved files'
                       WHERE id=? AND status='RENDERING'""", (now, now, task_id))
            else:
                self.db.execute(
                    """UPDATE tasks SET status=CASE WHEN youtube_id IS NULL THEN 'UPLOAD_FAILED'
                       ELSE 'METADATA_FAILED' END, next_retry_at=?, updated_at=?,
                       last_error='Upload interrupted; continue from saved progress'
                       WHERE status IN ('UPLOADING', 'UPLOADING_METADATA')""", (now, now))

    def rendering_tasks(self):
        return [Task.from_row(row) for row in self.db.execute(
            "SELECT * FROM tasks WHERE status='RENDERING' ORDER BY id")]

    def claim_render(self, now=None, max_concurrent=1):
        now = int(time.time()) if now is None else now
        with self.transaction():
            active = self.db.execute("SELECT COUNT(*) FROM tasks WHERE status='RENDERING'").fetchone()[0]
            if active >= max_concurrent:
                return None
            row = self.db.execute(
                """SELECT * FROM tasks WHERE status IN ('PENDING','RENDER_FAILED')
                   AND (next_retry_at IS NULL OR next_retry_at<=?)
                   ORDER BY CASE status WHEN 'RENDER_FAILED' THEN 0 ELSE 1 END,
                   priority DESC, id LIMIT 1""", (now,)).fetchone()
            if row:
                self._claim(row["id"], Status.RENDERING, now)
                return self.get(row["id"])
        return None

    def has_render_work(self):
        return self.db.execute(
            """SELECT 1 FROM tasks WHERE status IN ('PENDING','RENDER_FAILED')
               AND (next_retry_at IS NULL OR next_retry_at<=?) LIMIT 1""", (int(time.time()),)
        ).fetchone() is not None

    def claim_upload(self, now=None):
        """A failed upload's latest retry time is the global upload gate."""
        now = int(time.time()) if now is None else now
        with self.transaction():
            if self.db.execute(
                "SELECT 1 FROM tasks WHERE status IN ('UPLOADING','UPLOADING_METADATA')"
            ).fetchone():
                return None
            gate = self.db.execute(
                "SELECT MAX(next_retry_at) FROM tasks WHERE status IN ('UPLOAD_FAILED','METADATA_FAILED')"
            ).fetchone()[0]
            if gate is not None and now < gate:
                return None
            row = self.db.execute(
                """SELECT t.* FROM tasks t
                   WHERE t.status IN ('RENDERED','UPLOAD_FAILED','VIDEO_UPLOADED','METADATA_FAILED')
                   AND (t.next_retry_at IS NULL OR t.next_retry_at<=?)
                   AND NOT EXISTS (
                       SELECT 1 FROM tasks previous
                       WHERE previous.story=t.story AND previous.status!='UPLOADED'
                         AND CAST(json_extract(previous.chapters,'$[0]') AS INTEGER) <
                             CAST(json_extract(t.chapters,'$[0]') AS INTEGER)
                   )
                   ORDER BY CASE WHEN t.status IN ('UPLOAD_FAILED','METADATA_FAILED') THEN 0
                                 WHEN t.status='VIDEO_UPLOADED' THEN 1 ELSE 2 END,
                            t.priority DESC, t.id LIMIT 1""", (now,)).fetchone()
            if row:
                status = Status.UPLOADING_METADATA if row["youtube_id"] else Status.UPLOADING
                self._claim(row["id"], status, now)
                return self.get(row["id"])
        return None

    def _claim(self, task_id, status, now):
        self.db.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status, now, task_id))

    def rendered(self, task_id, duration):
        self._complete_stage(task_id, Status.RENDERED, duration)

    def needs_render(self, task_id):
        self._complete_stage(task_id, Status.PENDING)

    def record_duration(self, task_id, duration):
        self.db.execute("UPDATE tasks SET duration_seconds=?, updated_at=? WHERE id=?",
                        (duration, int(time.time()), task_id))

    def uploaded(self, task_id):
        self._complete_stage(task_id, Status.UPLOADED)

    def _complete_stage(self, task_id, status, duration=None):
        self.db.execute(
            """UPDATE tasks SET status=?, next_retry_at=NULL, last_error=NULL,
               duration_seconds=COALESCE(?,duration_seconds), updated_at=?
               WHERE id=?""", (status, duration, int(time.time()), task_id))

    def remember_upload(self, task_id, uri, size, mtime_ns):
        self.db.execute(
            """UPDATE tasks SET upload_uri=?, upload_size=?, upload_mtime_ns=?, updated_at=? WHERE id=?""",
            (uri, size, mtime_ns, int(time.time()), task_id))

    def video_uploaded(self, task_id, video_id):
        self.db.execute(
            """UPDATE tasks SET status='UPLOADING_METADATA', youtube_id=?, upload_uri=NULL,
               upload_size=NULL, upload_mtime_ns=NULL, next_retry_at=NULL, updated_at=? WHERE id=?""",
            (video_id, int(time.time()), task_id))

    def fail(self, task_id, status, error, retry_at, now=None):
        now = int(time.time()) if now is None else now
        self.db.execute(
            """UPDATE tasks SET status=?, last_error=?, next_retry_at=?, retry_count=retry_count+1,
               updated_at=? WHERE id=?""", (status, error[:2000], retry_at, now, task_id))

    def retry(self, task_id):
        with self.transaction():
            task = self.get(task_id)
            if not task or task.status not in (Status.RENDER_FAILED, Status.UPLOAD_FAILED, Status.METADATA_FAILED):
                raise ValueError("Only failed tasks are eligible for a manual retry.")
            self.db.execute("UPDATE tasks SET next_retry_at=NULL, updated_at=? WHERE id=?",
                            (int(time.time()), task_id))

    def resolve(self, task_id, video_id=None):
        """An operator verified the outcome of an uncertain upload."""
        with self.transaction():
            task = self.get(task_id)
            if not task or task.status != Status.UPLOAD_REVIEW:
                raise ValueError("Only tasks requiring upload review can be resolved.")
            if task.youtube_id and task.youtube_id != video_id:
                raise ValueError("This task already has a known YouTube video ID.")
            status = Status.VIDEO_UPLOADED if video_id else Status.UPLOAD_FAILED
            self.db.execute(
                """UPDATE tasks SET status=?, youtube_id=?, upload_uri=NULL,
                   upload_size=NULL, upload_mtime_ns=NULL, next_retry_at=NULL, last_error=NULL, updated_at=?
                   WHERE id=?""", (status, video_id, int(time.time()), task_id))
