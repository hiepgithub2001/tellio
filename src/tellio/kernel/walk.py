"""Which jobs can start now, in the order to try them.

A job is ready when it is pending, due, and every job in its depends_on is done. Ready jobs go:
  1. highest priority first (a job takes the highest priority of the pending jobs waiting on it),
  2. then jobs whose depends_on is done before jobs with no depends_on (a chain goes on first),
  3. then the lowest id.
"""

import time

from .job import DONE, FAILED, PENDING


def _note(store, job, reason):
    """Save why a job cannot start; log it only when it changed."""
    if store.block(job.id, reason) and reason:
        print(f"wait job {job.id}: {reason}", flush=True)


def _unfinished(jobs, job):
    return [(d, jobs.get(d)) for d in job.depends_on if jobs.get(d) is None or jobs[d].status != DONE]


def _why_stuck(jobs, job):
    """Follow the first unfinished dependency down the chain: a reason when the chain can never
    move (a missing or failed job, a cycle), None when it only has to wait for its turn."""
    seen = {job.id}
    while waiting := _unfinished(jobs, job):
        first_id, first = waiting[0]
        if first is None:
            return f"depends on job {first_id}, which does not exist"
        if first.status == FAILED:
            return f"waiting on job {first.id} (failed)"
        if first.id in seen:
            return "dependency cycle"
        seen.add(first.id)
        job = first
    return None


def _priorities(jobs, pending):
    """Each pending job's priority, raised to that of any pending job that waits on it, directly or not."""
    rank = {j.id: j.priority for j in pending}
    for top in sorted(pending, key=lambda j: -j.priority):
        stack, seen = [top], set()
        while stack:
            for d, dep in _unfinished(jobs, stack.pop()):
                if dep is not None and dep.status == PENDING and d not in seen:
                    seen.add(d)
                    rank[d] = max(rank[d], top.priority)
                    stack.append(dep)
    return rank


def candidates(store, at: float):
    """Yield the ready jobs in order. Every other pending job gets its reason, or none while it only
    waits for a dependency to finish (`tellio jobs list` shows needs=)."""
    jobs = store.all()
    pending = [j for j in jobs.values() if j.status == PENDING]
    rank = _priorities(jobs, pending)
    ready = []
    for job in pending:
        if _unfinished(jobs, job):
            _note(store, job, _why_stuck(jobs, job))
        elif job.run_after > at:
            when = time.strftime("%d %b %H:%M", time.gmtime(job.run_after))
            _note(store, job, f"waits until {when} UTC ({job.last_error})")
        else:
            ready.append(job)
    yield from sorted(ready, key=lambda j: (-rank[j.id], 0 if j.depends_on else 1, j.id))
