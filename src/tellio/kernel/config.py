"""config/jobs.json: probes, shared concurrency caps and one entry per kind."""

from tellio.adapters.config import load_config


def load(name="jobs.json") -> tuple[list[str], dict[str, dict], dict[str, int]]:
    cfg = dict(load_config(name))
    probes = cfg.pop("probes", [])
    shared_caps = cfg.pop("shared_caps", {})
    if any(type(cap) is not int or cap < 1 for cap in shared_caps.values()):
        raise ValueError("Shared concurrency caps must be positive integers")
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}   # "_comment" keys
    for kind, settings in cfg.items():
        unknown = set(settings.get("shared_groups", [])) - set(shared_caps)
        if unknown:
            raise ValueError(f"{kind}: unknown shared groups {sorted(unknown)}")
    return probes, cfg, shared_caps
