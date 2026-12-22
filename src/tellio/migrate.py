"""One-offs. migrate: the old task queue (state/tasks.sqlite3) becomes jobs (state/jobs.sqlite3); the old
file is only read, and stays as a backup. split_uploads: each youtube_upload job becomes a ytb_clip_upload
job and a ytb_metadata_upload job after it."""

import json
import sqlite3
from collections import Counter

from tellio.kinds.ytb_clip_upload.plan import CLIP, METADATA, key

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
        upload_id, _ = store.add(CLIP, payload, key=key(CLIP, story, chapters),
                                 depends_on=depends, status=job_status, run_after=run_after,
                                 last_error=error, checkpoint=checkpoint_of(t), **common)
        counts[CLIP, job_status] += 1
        meta_status = "done" if job_status == "done" else "pending"
        store.add(METADATA, payload, key=key(METADATA, story, chapters), depends_on=[upload_id],
                  status=meta_status, priority=t["priority"])
        counts[METADATA, meta_status] += 1
        previous[story] = upload_id
    return counts


FILM_METADATA = ("youtube_thumbnail", "youtube_playlist", "youtube_captions")


def split_uploads(store):
    """Each youtube_upload job becomes a ytb_clip_upload job, keeping its id (so the jobs that wait for it
    still do), status, cooldown and video, and gets a ytb_metadata_upload job after it: done when the upload
    was done, else pending. A film's thumbnail, playlist and subtitle marks move to the metadata job.
    Safe to run twice. Returns counts by kind and status."""
    counts = Counter()
    for job in store.all().values():
        if job.kind != "youtube_upload":
            continue
        if job.status == "running":
            raise ValueError(f"Job {job.id} is running: wait for it, then split again.")
        clip_cp, meta_cp = dict(job.checkpoint), {}
        if job.payload.get("film"):
            meta_cp = {k: clip_cp.pop(k) for k in FILM_METADATA if k in clip_cp}
            clip_cp.pop("captions_sent", None)
        keys = [job.key.replace("youtube_upload:", f"{kind}:", 1) if job.key else None for kind in (CLIP, METADATA)]
        store.db.execute("UPDATE jobs SET kind=?, key=?, checkpoint=? WHERE id=? AND kind='youtube_upload'",
                         (CLIP, keys[0], json.dumps(clip_cp), job.id))
        status = "done" if job.status == "done" else "pending"
        store.add(METADATA, job.payload, key=keys[1], depends_on=[job.id], status=status,
                  priority=job.priority, checkpoint=meta_cp)
        counts[CLIP, job.status] += 1
        counts[METADATA, status] += 1
    return counts
