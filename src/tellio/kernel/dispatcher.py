"""One cron tick: lock, recover, probe, walk, admit, claim, spawn, exit. It never waits for work.
A dry run takes no lock and changes nothing: it prints what a tick would do now."""

import os
import time

from . import paths
from .admit import admit
from .clock import now
from .job import RUNNING
from .locks import try_lock, wait_lock
from .registry import HANDLERS
from .resources import read_all
from .spawn import spawn
from .walk import candidates


def recover(store, lock_dir, dry_run=False) -> list[int]:
    """A running job whose lock we can take has no executor: a crash or a NAS restart."""
    recovered = []
    for job in store.all().values():
        if job.status != RUNNING:
            continue
        fd = try_lock(lock_dir / f"{job.id}.lock")
        if fd is None:
            continue                                  # its executor holds the lock: alive
        try:
            recovered.append(job.id)
            if dry_run:
                print(f"would recover: job {job.id} executor died", flush=True)
            else:
                store.requeue(job.id, "executor died")
                print(f"recover: job {job.id} executor died, back to pending", flush=True)
        finally:
            os.close(fd)
    return recovered


def tick(store, kinds: dict, probes, *, lock_dir=paths.LOCKS, log_dir=paths.LOGS,
         dispatch_lock=paths.DISPATCH_LOCK, spawner=spawn, wait=0, only=None, dry_run=False, jobs=None) -> list[int]:
    """Start every job that fits now; return their ids. Cron and the tick after a Done share one
    lock: cron exits when it is taken (wait=0); the tick after a Done waits up to `wait` seconds.
    only: a set of kinds; jobs of other kinds are left as they are.
    jobs: a set of job ids; other jobs are left as they are (Start on the review page).
    dry_run: takes no lock and changes nothing; prints what a tick would do now and returns the
    ids it would start."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    if dry_run:
        return _walk(store, kinds, probes, lock_dir, log_dir, spawner, only, dry_run=True, jobs=jobs)
    dispatch_lock.parent.mkdir(parents=True, exist_ok=True)
    admission = wait_lock(dispatch_lock, wait) if wait else try_lock(dispatch_lock)
    if admission is None:
        print("Another tick is running.", flush=True)
        return []
    try:
        return _walk(store, kinds, probes, lock_dir, log_dir, spawner, only, dry_run=False, jobs=jobs)
    finally:
        os.close(admission)


def _walk(store, kinds, probes, lock_dir, log_dir, spawner, only, dry_run, jobs=None) -> list[int]:
    head = time.strftime("%Y-%m-%d %H:%M:%S UTC ", time.gmtime(now())) + ("dry run" if dry_run else "tick")
    print(head + (f", only {', '.join(sorted(only))}" if only else ""), flush=True)
    recover(store, lock_dir, dry_run)
    free, unknown = read_all(probes)
    for problem in unknown:
        print(f"probe unknown: {problem}", flush=True)
    started_resources: set[str] = set()
    launched: list[int] = []
    planned: dict[str, int] = {}                      # dry run: starts it would make, per kind
    at = now()

    def wait(job, reason):
        if dry_run:
            print(f"would wait job {job.id}: {reason}", flush=True)
        elif store.block(job.id, reason):
            print(f"wait job {job.id}: {reason}", flush=True)

    for job in candidates(store, at, only, record=not dry_run):
        if jobs is not None and job.id not in jobs:
            continue
        if job.kind not in HANDLERS or job.kind not in kinds:
            wait(job, f"kind {job.kind!r} is not configured")
            continue
        handler = HANDLERS[job.kind](kinds[job.kind])
        reason = admit(handler, job, free=free, started=started_resources,
                       running=store.count_running(job.kind) + planned.get(job.kind, 0),
                       cooldown_until=store.cooldown_until(job.kind), at=at)
        if reason:
            wait(job, reason)
            continue
        needs = f" (needs {job.depends_on}: done)" if job.depends_on else ""
        if dry_run:
            planned[job.kind] = planned.get(job.kind, 0) + 1
            launched.append(job.id)
            started_resources |= set(handler.required_peak(job))
            print(f"would start job {job.id} {job.kind}{needs}", flush=True)
            continue
        fd = try_lock(lock_dir / f"{job.id}.lock")
        if fd is None:
            continue
        if not store.claim(job.id):
            os.close(fd)
            continue
        try:
            pid = spawner(job.id, fd, log_dir, database=store.path)
        except Exception as e:
            store.requeue(job.id, f"spawn failed: {e}")
            print(f"spawn failed for job {job.id}: {e}", flush=True)
            continue
        store.set_pid(job.id, pid)
        launched.append(job.id)
        started_resources |= set(handler.required_peak(job))
        print(f"start job {job.id} {job.kind}{needs} pid {pid}", flush=True)
    if dry_run:
        print(f"would start {len(launched)} job(s)", flush=True)
    return launched
