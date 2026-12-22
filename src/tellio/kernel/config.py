"""config/jobs.json: "probes", then one entry per kind (its name is the kind)."""

from tellio.adapters.config import load_config


def load(name="jobs.json") -> tuple[list[str], dict[str, dict]]:
    cfg = dict(load_config(name))
    probes = cfg.pop("probes", [])
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}   # "_comment" keys
    return probes, cfg
