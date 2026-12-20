"""One cron tick: lock, recover, probe, walk, admit, claim, spawn, exit. It never waits for work."""

import os
import time

from . import paths
from .admit import admit
from .clock import now
from .job import RUNNING
from .locks import try_lock
from .registry import HANDLERS
from .resources import read_all
from .spawn import spawn
from .walk import candidates


def recover(store, lock_dir) -> list[int]:
    """A running job whose lock we can take has no executor: a crash or a NAS restart."""
    recovered = []
    for job in store.all().values():
        if job.status != RUNNING:
            continue
        fd = try_lock(lock_dir / f"{job.id}.lock")
        if fd is None:
            continue                                  # its executor holds the lock: alive
        try:
            store.requeue(job.id, "executor died")
            recovered.append(job.id)
            print(f"recover: job {job.id} executor died, back to pending", flush=True)
        finally:
            os.close(fd)
    return recovered


def tick(store, kinds: dict, probes, *, lock_dir=paths.LOCKS, log_dir=paths.LOGS,
         dispatch_lock=paths.DISPATCH_LOCK, spawner=spawn) -> list[int]:
    """Start every job that fits now; return their ids."""
    dispatch_lock.parent.mkdir(parents=True, exist_ok=True)
    admission = try_lock(dispatch_lock)
    if admission is None:
        print("Another tick is running.", flush=True)
        return []
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        print(time.strftime("%Y-%m-%d %H:%M:%S UTC tick", time.gmtime(now())), flush=True)
        recover(store, lock_dir)
        free, unknown = read_all(probes)
        for problem in unknown:
            print(f"probe unknown: {problem}", flush=True)
        started_resources: set[str] = set()
        launched: list[int] = []
        at = now()
        for top, job in candidates(store, at):
            if job.id in launched:
                continue
            if job.kind not in HANDLERS or job.kind not in kinds:
                if store.block(top.id, f"kind {job.kind!r} is not configured"):
                    print(f"skip job {job.id}: kind {job.kind!r} is not configured", flush=True)
                continue
            handler = HANDLERS[job.kind](kinds[job.kind])
            reason = admit(handler, job, free=free, started=started_resources,
                           running=store.count_running(job.kind),
                           cooldown_until=store.cooldown_until(job.kind), at=at)
            if reason:
                if store.block(top.id, reason if top.id == job.id else f"job {job.id}: {reason}"):
                    print(f"wait job {top.id}: {reason}" + ("" if top.id == job.id else f" (job {job.id})"),
                          flush=True)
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
            started_resources |= set(handler.peak)
            print(f"start job {job.id} {job.kind}" + ("" if top.id == job.id else f" (for job {top.id})")
                  + f" pid {pid}", flush=True)
        return launched
    finally:
        os.close(admission)
