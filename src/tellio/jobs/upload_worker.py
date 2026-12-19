"""Consume one eligible rendered video or incomplete YouTube upload."""

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from tellio.core.config import load_config
from tellio.core.storage import load_json, save_chapters, story_dir
from tellio.core.locking import worker_lock
from tellio.jobs.models import Status
from tellio.jobs.planning import metadata_complete, ready, youtube_config
from tellio.jobs.repository import DEFAULT_DATABASE, Repository
from tellio.media.video import mp4_path, mp4_seconds, srt_path
from tellio.publishing import uploader
from tellio.publishing.youtube_client import QuotaExceeded, UploadSession, UploadUncertain, login, long_uploads_allowed

RETRY_SECONDS = 2 * 60 * 60


def retry_at(error, now=None):
    now = int(time.time()) if now is None else now
    cause = error.__cause__ if isinstance(error, QuotaExceeded) else error
    if b"quotaExceeded" in getattr(cause, "content", b""):
        pacific = datetime.fromtimestamp(now, timezone.utc).astimezone(ZoneInfo("America/Los_Angeles"))
        midnight = datetime.combine(pacific.date() + timedelta(days=1), datetime.min.time(), pacific.tzinfo)
        return int(midnight.timestamp())
    return now + RETRY_SECONDS


def _load_video(task):
    book = load_json(story_dir(task.story) / "book.json")
    by_number = {chapter["n"]: chapter for chapter in book["chapters"]}
    chapters = [by_number[n] for n in task.chapters]
    ids = {c["youtube_id"] for c in chapters if c.get("youtube_id")}
    if task.youtube_id:
        ids.add(task.youtube_id)
    if len(ids) > 1:
        raise UploadUncertain("The group's chapters already belong to different videos.")
    video_id = next(iter(ids), None)
    if video_id:
        if not task.youtube_id and any(not c.get("youtube_id") for c in chapters):
            raise UploadUncertain("Only some chapters in this task have an existing video ID.")
        outside = [c["n"] for c in book["chapters"] if c.get("youtube_id") == video_id and c["n"] not in task.chapters]
        if outside:
            raise UploadUncertain("The existing video includes chapters outside this task.")
    return book, chapters, video_id


def _starts(task, chapters, existing_video):
    if existing_video and all("youtube_start" in c for c in chapters):
        return [c["youtube_start"] for c in chapters], task.duration_seconds
    starts, total = [], 0.0
    for n in task.chapters:
        starts.append(total)
        video = mp4_path(task.story, n)
        if video.is_file():
            total += mp4_seconds(video)
        elif len(chapters) > 1:
            raise RuntimeError(f"Chapter {n} needs its video or saved subtitle offset.")
    return starts, total


def _process(repo, task, client):
    book, chapters, video_id = _load_video(task)
    cfg = youtube_config(task.story)
    if video_id:
        if not task.youtube_id or task.upload_uri:
            repo.video_uploaded(task.id, video_id)
        for chapter in chapters:
            chapter["youtube_id"] = video_id
        # Reconcile a saved SQLite video ID after a crash before book.json was written.
        save_chapters(task.story, chapters)
        if metadata_complete(chapters, cfg):
            for chapter in chapters:
                chapter["status"] = "uploaded"
            save_chapters(task.story, chapters)
            repo.uploaded(task.id)
            return
    elif not ready(task.story, task.chapters):
        if task.upload_uri:
            raise UploadUncertain("Rendered files for a resumable upload are missing.")
        repo.needs_render(task.id)
        print(f"Task {task.id} returned to PENDING because rendered files are missing.")
        return

    if not all(c.get("youtube_captions") for c in chapters):
        subtitles = [srt_path(task.story, n) for n in task.chapters]
        if any(not path.is_file() or path.stat().st_size == 0 for path in subtitles):
            raise RuntimeError("One or more chapter subtitle files are missing.")

    starts, duration = _starts(task, chapters, bool(video_id))
    if duration is not None:
        repo.record_duration(task.id, duration)
    # When the video is already published, its markers can be recovered from the chapter offsets.
    if video_id and len(chapters) > 1:
        for chapter, start in zip(chapters, starts):
            chapter["youtube_start"] = round(start, 1)
        save_chapters(task.story, chapters)

    yt = client(interactive=False)
    if not video_id and duration and duration > uploader.SHORT_LIMIT and not long_uploads_allowed(yt):
        raise RuntimeError("This channel does not allow long uploads.")

    session = UploadSession(
        task.upload_uri if not video_id else None, task.upload_size, task.upload_mtime_ns,
        lambda uri, size, mtime: repo.remember_upload(task.id, uri, size, mtime),
        lambda uploaded_id: repo.video_uploaded(task.id, uploaded_id),
    )
    uploader.upload_video(yt, task.story, book, chapters, starts, cfg, cfg["privacy"],
                          session=session, strict_metadata=True)
    if not metadata_complete(chapters, cfg):
        raise RuntimeError("Video metadata is incomplete.")
    repo.uploaded(task.id)


def run_once(database=DEFAULT_DATABASE, client=login):
    cfg = load_config("workers.json")["upload"]
    if not cfg["enabled"]:
        print("Upload worker is disabled.")
        return
    if cfg["max_concurrent"] != 1:
        raise ValueError("The upload worker supports max_concurrent=1.")
    with Repository(database) as repo, worker_lock(repo.path, "upload") as locked:
        if not locked:
            print("Upload worker is already running.")
            return
        repo.recover("upload")
        task = repo.claim_upload()
        if not task:
            print("No eligible upload task (waiting for rendering, retry time, or earlier chapters).")
            return
        print(f"Uploading task {task.id}: {task.label}", flush=True)
        try:
            _process(repo, task, client)
            print(f"Task {task.id} {repo.get(task.id).status}", flush=True)
        except (Exception, SystemExit) as error:
            latest = repo.get(task.id)
            cause = error.__cause__ if isinstance(error, QuotaExceeded) else error
            message = str(cause) or type(error).__name__
            if latest.upload_uri:
                message = message.replace(latest.upload_uri, "[upload session]")
            if isinstance(error, UploadUncertain):
                status, next_retry = Status.UPLOAD_REVIEW, None
            else:
                status = Status.METADATA_FAILED if latest.youtube_id else Status.UPLOAD_FAILED
                next_retry = retry_at(error)
            repo.fail(task.id, status, message, next_retry)
            print(f"Task {task.id} {status}: {message}", flush=True)
