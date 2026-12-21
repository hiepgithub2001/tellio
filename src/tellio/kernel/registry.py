"""Kinds plug in here: a Handler subclass plus one entry in config/jobs.json."""

import importlib

HANDLERS: dict[str, type["Handler"]] = {}


class Handler:
    kind: str

    def __init__(self, config: dict):
        self.config = config                      # this kind's entry in config/jobs.json
        self.peak = config.get("peak", {})        # resource -> estimated peak; tuned in config

    def can_start(self, job) -> str | None:
        """An extra admission check of this kind: a reason to wait, or None."""
        return None

    def required_peak(self, job):
        return self.peak

    def run(self, job, ctx):
        """Do the work and return an Outcome. An exception means Retry after retry_after_min."""
        raise NotImplementedError


def register(cls):
    HANDLERS[cls.kind] = cls
    return cls


def load_kinds(names) -> None:
    """Importing tellio.kinds.<name>.handler registers it."""
    for name in names:
        importlib.import_module(f"tellio.kinds.{name}.handler")
        if name not in HANDLERS:
            raise ValueError(f"tellio.kinds.{name}.handler registers no handler named {name!r}")
