"""config/jobs.json: "probes", then one entry per kind (its name is the kind)."""

from tellio.adapters.config import load_config


def auto_start(name="jobs.json") -> bool:
    """jobs.json "auto_start": false leaves new jobs pending: nothing ticks after a job ends or a review
    action; only a tick started by hand (or a cron line) starts jobs."""
    return bool(load_config(name).get("auto_start", True))


def load(name="jobs.json") -> tuple[list[str], dict[str, dict]]:
    cfg = dict(load_config(name))
    probes = cfg.pop("probes", [])
    cfg.pop("auto_start", None)
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}   # "_comment" keys
    return probes, cfg
