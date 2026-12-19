"""Consume at most one rendering task per scheduler invocation."""

import time

from tellio.infrastructure import gpu
from tellio.core.locking import worker_lock
from tellio.jobs.models import Status
from tellio.jobs.planning import ready
from tellio.jobs.repository import Repository, DEFAULT_DATABASE
from tellio.media.video import mp4_path, mp4_seconds

RETRY_SECONDS = 30 * 60


def run_once(database=DEFAULT_DATABASE, renderer=gpu.render, available=gpu.available):
    with Repository(database) as repo, worker_lock(repo.path, "render") as locked:
        if not locked:
            print("Render worker is already running.")
            return
        repo.recover("render")
        if not repo.has_render_work():
            print("No eligible rendering task.")
            return
        if not available():
            print("GPU PC is unavailable.")
            return
        task = repo.claim_render()
        if not task:
            return
        print(f"Rendering task {task.id}: {task.label}", flush=True)
        try:
            if not ready(task.story, task.chapters):
                renderer(task.story, task.chapters)
            if not ready(task.story, task.chapters):
                raise RuntimeError("Some chapter videos or subtitles are missing after rendering.")
            duration = sum(mp4_seconds(mp4_path(task.story, n)) for n in task.chapters)
            repo.rendered(task.id, duration)
            print(f"Task {task.id} RENDERED", flush=True)
        except (Exception, SystemExit) as error:
            repo.fail(task.id, Status.RENDER_FAILED, str(error), int(time.time()) + RETRY_SECONDS)
            print(f"Task {task.id} RENDER_FAILED: {error}", flush=True)
