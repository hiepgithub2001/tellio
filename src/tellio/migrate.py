"""One-off: the old task queue (state/tasks.sqlite3) becomes jobs (state/jobs.sqlite3).
The old file is only read, and stays as a backup."""

import json
import sqlite3
from collections import Counter

from tellio.kinds.youtube_upload.plan import key

UPLOAD_DONE = {"UPLOADED"}
UPLOAD_PENDING = {"RENDERED", "UPLOADING", "UPLOAD_FAILED", "VIDEO_UPLOADED", "UPLOADING_METADATA", "METADATA_FAILED"}
NEEDS_RENDER = {"PENDING", "RENDERING", "RENDER_FAILED"}
REVIEW = {"UPLOAD_REVIEW"}


def read_tasks(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in db.execute("SELECT * FROM tasks")]
    finally:
        db.close()
    for row in rows:
        row["chapters"] = json.loads(row["chapters"])
    return sorted(rows, key=lambda r: (r["story"], r["chapters"][0]))


def is_quota(error):
    return bool(error) and ("quota" in error.lower() or "uploadLimitExceeded" in error)


def checkpoint_of(task):
    cp = {"youtube_id": task["youtube_id"], "duration": task["duration_seconds"],
          "upload_uri": task["upload_uri"], "upload_size": task["upload_size"],
          "upload_mtime_ns": task["upload_mtime_ns"]}
    return {k: v for k, v in cp.items() if v is not None}


def migrate(tasks, store):
    """Add one job (two for a group not yet rendered) per old task. Returns counts by kind and
    status. Keys make it safe to run twice: jobs already there are kept as they are."""
    counts = Counter()
    unknown = sorted({t["status"] for t in tasks} - UPLOAD_DONE - UPLOAD_PENDING - NEEDS_RENDER - REVIEW)
    if unknown:
        raise ValueError(f"Unknown old statuses: {unknown}")
    previous = {}
    for t in tasks:
        story, chapters, status = t["story"], t["chapters"], t["status"]
        payload = {"story": story, "chapters": chapters}
        depends = [previous[story]] if story in previous else []
        common = dict(priority=t["priority"], attempts=t["retry_count"])
        if status in NEEDS_RENDER:
            run_after = (t["next_retry_at"] or 0) if status == "RENDER_FAILED" else 0
            error = f"retry: {t['last_error']}" if status == "RENDER_FAILED" and t["last_error"] else None
            render_id, _ = store.add("audiobook_render", payload, key=key("audiobook_render", story, chapters),
                                     run_after=run_after, last_error=error, **common)
            counts["audiobook_render", "pending"] += 1
            depends.append(render_id)
            job_status, run_after, error = "pending", 0, None
            common["attempts"] = 0
        elif status in UPLOAD_DONE:
            job_status, run_after, error = "done", 0, None
        elif status in REVIEW:
            job_status, run_after = "failed", 0
            error = f"fatal: {t['last_error'] or 'upload outcome uncertain'} Check YouTube, then run tellio jobs resolve."
        else:
            job_status, run_after = "pending", t["next_retry_at"] or 0
            error = t["last_error"]
            if error:
                error = ("cooldown: " if is_quota(error) else "retry: ") + error
        upload_id, _ = store.add("youtube_upload", payload, key=key("youtube_upload", story, chapters),
                                 depends_on=depends, status=job_status, run_after=run_after,
                                 last_error=error, checkpoint=checkpoint_of(t), **common)
        counts["youtube_upload", job_status] += 1
        previous[story] = upload_id
    return counts
