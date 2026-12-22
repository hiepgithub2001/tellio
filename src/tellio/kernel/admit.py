"""Best-effort admission: compare live readings with the kind's estimated peak. Nothing is reserved."""

import time


def admit(handler, job, *, free, started, running, cooldown_until, at, peak=None, shared=()) -> str | None:
    """Return why the job must wait, or None to start it."""
    cfg = handler.config
    if not cfg.get("enabled", True):
        return f"{handler.kind} is disabled in config/jobs.json"
    cap = cfg.get("max_concurrent", 1)
    if running >= cap:
        return f"{handler.kind}: {running} running, cap {cap}"
    for group, count, limit in shared:
        if count >= limit:
            return f"{group}: {count} running, shared cap {limit}"
    if cooldown_until > at:
        when = time.strftime("%d %b %H:%M", time.gmtime(cooldown_until))
        return f"{handler.kind} cooling down until {when} UTC"
    if peak is None:
        peak = handler.required_peak(job)
    for resource, amount in peak.items():
        if resource in started:
            return f"{resource}: one start per tick"
        if resource not in free:
            return f"{resource}: unknown"
        if free[resource] < amount:
            return f"{resource}: free {free[resource]:.1f} < peak {amount}"
    return handler.can_start(job)
