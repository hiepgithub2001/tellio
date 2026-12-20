"""Helpers for handlers that run an existing Tellio command as a child process, the way a person would."""

from tellio.adapters.process import run_module  # noqa: F401  (handlers take it from here)


def flags(payload, names):
    """--name value for each name present in payload; a True value is a bare --name."""
    args = []
    for name in names:
        value = payload.get(name)
        if value is None or value is False:
            continue
        flag = "--" + name.replace("_", "-")
        args += [flag] if value is True else [flag, str(value)]
    return args


def need(payload, *keys):
    missing = [k for k in keys if not payload.get(k)]
    if missing:
        raise ValueError(f"payload needs {', '.join(missing)}")
