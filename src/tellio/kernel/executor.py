"""Template method: the kernel owns the lifecycle; a kind supplies run()."""

import signal
import time
import traceback

from .clock import now
from .context import Context
from .job import Done, Fatal, Retry
from .registry import HANDLERS


class TimedOut(BaseException):
    """Raised in the job when its kind's timeout_min passes. A BaseException, so a handler's
    `except Exception` cannot turn it into a retry."""


def _alarm(signum, frame):
    raise TimedOut


def execute(store, kinds: dict, job_id: int, after_done=None, after_retry=None):
    """Run one job. The job lock was inherited from the dispatcher and is held until exit.
    after_done(): called when the job ends Done or Fatal (the CLI runs a tick, so jobs that need it, or that
    wait for the resource it held, start now).
    after_retry(at): called when it ends Retry, with the time the retry is due (the CLI ticks then)."""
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
        limit = handler.config.get("timeout_min")
        if limit:
            signal.signal(signal.SIGALRM, _alarm)
            signal.setitimer(signal.ITIMER_REAL, limit * 60)
        try:
            outcome = handler.run(job, ctx)
        except TimedOut:                               # stuck: a person decides, never retried
            traceback.print_exc()
            outcome = Fatal(f"timed out after {limit:g} min")
        except (Exception, SystemExit) as e:           # scripts stop with SystemExit too
            traceback.print_exc()
            delay = handler.config.get("retry_after_min", 30) * 60
            outcome = Retry(now() + delay, f"{type(e).__name__}: {e}"[:1500])
        finally:
            if limit:
                signal.setitimer(signal.ITIMER_REAL, 0)
    store.finish(job_id, outcome)
    ctx.log(f"end: {outcome}")
    follow = (lambda: after_done()) if isinstance(outcome, (Done, Fatal)) and after_done else \
        (lambda: after_retry(outcome.after)) if isinstance(outcome, Retry) and after_retry else None
    if follow:
        try:
            follow()
        except Exception:  # the outcome is stored either way; cron's tick starts the next ones
            traceback.print_exc()
    return outcome
