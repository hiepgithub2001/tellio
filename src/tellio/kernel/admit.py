"""Best-effort admission: compare live readings with the kind's estimated peak. Nothing is reserved."""

import time


def admit(handler, job, *, free, started, running, cooldown_until, at) -> str | None:
    """Return why the job must wait, or None to start it."""
    cfg = handler.config
    if not cfg.get("enabled", True):
        return f"{handler.kind} is disabled in config/jobs.json"
    cap = cfg.get("max_concurrent", 1)
    if running >= cap:
        return f"{handler.kind}: {running} running, cap {cap}"
    if cooldown_until > at:
        when = time.strftime("%d %b %H:%M", time.gmtime(cooldown_until))
        return f"{handler.kind} cooling down until {when} UTC"
    for resource, peak in handler.required_peak(job).items():
        if resource in started:
            return f"{resource}: one start per tick"
        if resource not in free:
            return f"{resource}: unknown"
        if free[resource] < peak:
            return f"{resource}: free {free[resource]:.1f} < peak {peak}"
    return handler.can_start(job)
