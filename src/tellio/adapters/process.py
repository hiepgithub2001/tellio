"""Tellio's own commands as child processes on this machine."""

import os
import subprocess
import sys

from tellio.adapters.config import ROOT

Failed = subprocess.CalledProcessError


def run_module(module, args, env=None):
    """`python -u -m module args` from the project folder; a non-zero exit raises Failed."""
    full_env = dict(os.environ, **(env or {}))
    full_env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), full_env.get("PYTHONPATH")]))
    subprocess.run([sys.executable, "-u", "-m", module, *map(str, args)], cwd=ROOT, env=full_env, check=True)
