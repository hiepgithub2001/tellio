"""Consume at most one rendering task per scheduler invocation."""

import time
from contextlib import ExitStack

from tellio.infrastructure import gpu
from tellio.core.config import load_config
from tellio.core.locking import worker_lock
from tellio.jobs.models import Status
from tellio.jobs.planning import ready
from tellio.jobs.repository import Repository, DEFAULT_DATABASE
from tellio.media.video import mp4_path, mp4_seconds

RETRY_SECONDS = 30 * 60


def run_once(database=DEFAULT_DATABASE, renderer=gpu.render_task, resources=gpu.resources,
             task_idle=gpu.task_idle):
    cfg = load_config("workers.json")["render"]
    if not cfg["enabled"]:
        print("Render worker is disabled.")
        return
    limit = cfg["max_concurrent"]
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("Render max_concurrent must be a positive integer.")
    with Repository(database) as repo, ExitStack() as task_locks:
        # This is also the old render worker's lock, so an in-progress old job
        # can finish before concurrent admissions begin.
        with worker_lock(repo.path, "render") as locked:
            if not locked:
                print("Render scheduler is busy.")
                return
            for task in repo.rendering_tasks():
                with worker_lock(repo.path, f"render-task-{task.id}") as task_locked:
                    if task_locked and task_idle(task.story, task.chapters):
                        repo.recover("render", task_id=task.id)
            active = len(repo.rendering_tasks())
            if active >= limit:
                print(f"Render concurrency limit reached ({limit}).")
                return
            if not repo.has_render_work():
                print("No eligible rendering task.")
                return
            capacity = resources()
            if capacity is None:
                print("GPU PC resources are unavailable.")
                return
            free_vram, available_ram = capacity
            if (free_vram < cfg["min_free_vram_gb"] or
                    available_ram < cfg["min_available_ram_gb"]):
                print(f"Insufficient resources: {free_vram:.1f} GiB free VRAM, "
                      f"{available_ram:.1f} GiB available RAM.")
                return
            print(f"Render capacity: {active}/{limit} active, {free_vram:.1f} GiB free VRAM, "
                  f"{available_ram:.1f} GiB available RAM.", flush=True)
            task = repo.claim_render(max_concurrent=limit)
            if not task:
                return
            if not task_locks.enter_context(worker_lock(repo.path, f"render-task-{task.id}")):
                print(f"Render task {task.id} already has a worker.")
                return
        # The admission lock and SQL transaction have both been released. Only
        # this task's lock is held while it runs on the GPU PC.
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
            if not task_idle(task.story, task.chapters):
                print(f"Task {task.id} render status uncertain; waiting for its GPU lock: {error}", flush=True)
                return
            repo.fail(task.id, Status.RENDER_FAILED, str(error), int(time.time()) + RETRY_SECONDS)
            print(f"Task {task.id} RENDER_FAILED: {error}", flush=True)
