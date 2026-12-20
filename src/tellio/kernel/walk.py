"""Which job can start now: from each pending job, walk depends_on to the job that must run first."""

import time

from .job import DONE, FAILED, PENDING


def _stuck(store, top, reason):
    if store.block(top.id, reason):
        print(f"wait job {top.id}: {reason}", flush=True)


def candidates(store, at: float):
    """Yield (top, job) in priority order. `job` is pending, due, and has every dependency done.
    Chains that cannot move are skipped; stuck ones get a blocked_reason on their top job."""
    jobs = store.all()
    tops = sorted((j for j in jobs.values() if j.status == PENDING), key=lambda j: (-j.priority, j.id))
    for top in tops:
        job, seen = top, set()
        while True:
            if job.id in seen:
                _stuck(store, top, "dependency cycle")
                break
            seen.add(job.id)
            waiting = [(d, jobs.get(d)) for d in job.depends_on]
            waiting = [(d, j) for d, j in waiting if j is None or j.status != DONE]
            if not waiting:
                if job.status != PENDING:
                    break                         # running: this chain moves when it ends
                if job.run_after > at:
                    when = time.strftime("%d %b %H:%M", time.gmtime(job.run_after))
                    _stuck(store, top, f"job {job.id} waits until {when} UTC ({job.last_error})")
                    break
                yield top, job
                break
            first_id, first = waiting[0]
            if first is None:
                _stuck(store, top, f"depends on job {first_id}, which does not exist")
                break
            if first.status == FAILED:
                _stuck(store, top, f"waiting on job {first.id} (failed)")
                break
            job = first
