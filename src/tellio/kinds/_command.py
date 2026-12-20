"""Run an existing Tellio command as a child process, the way a person would."""

import subprocess
import sys

from tellio.core.config import ROOT


def run_module(module, args, env=None):
    """`python -m module args` on the NAS; a non-zero exit raises CalledProcessError."""
    import os
    full_env = dict(os.environ, **(env or {}))
    full_env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), full_env.get("PYTHONPATH")]))
    subprocess.run([sys.executable, "-u", "-m", module, *map(str, args)], cwd=ROOT, env=full_env, check=True)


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
