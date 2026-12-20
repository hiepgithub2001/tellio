"""Template method: the kernel owns the lifecycle; a kind supplies run()."""

import time
import traceback

from .clock import now
from .context import Context
from .job import Done, Fatal, Retry
from .registry import HANDLERS


def execute(store, kinds: dict, job_id: int, after_done=None):
    """Run one job. The job lock was inherited from the dispatcher and is held until exit.
    after_done(): called when the job ends Done (the CLI runs a tick, so jobs that need it start now)."""
    job = store.get(job_id)
    if job is None:
        print(f"No job {job_id}.", flush=True)
        return None
    ctx = Context(store, job)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now()))
    ctx.log(f"{stamp} start {job.kind} attempt {job.attempts}")
    if job.kind not in HANDLERS or job.kind not in kinds:
        outcome = Fatal(f"kind {job.kind!r} is not configured")
    else:
        handler = HANDLERS[job.kind](kinds[job.kind])
        try:
            outcome = handler.run(job, ctx)
        except (Exception, SystemExit) as e:           # scripts stop with SystemExit too
            traceback.print_exc()
            delay = handler.config.get("retry_after_min", 30) * 60
            outcome = Retry(now() + delay, f"{type(e).__name__}: {e}"[:1500])
    store.finish(job_id, outcome)
    ctx.log(f"end: {outcome}")
    if isinstance(outcome, Done) and after_done:
        try:
            after_done()
        except Exception:  # the job is done either way; cron's tick starts the next ones
            traceback.print_exc()
    return outcome
