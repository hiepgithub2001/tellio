"""Execute audiobook renders on the configured GPU worker."""

import shlex
import os
import subprocess
import sys

from tellio.core.config import ROOT, load_config

SSH_OPTIONS = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


def available():
    gpu = load_config("gpu.json")
    if not gpu.get("ssh"):
        return True
    try:
        return subprocess.run([*SSH_OPTIONS, gpu["ssh"], "true"], timeout=20,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def render(story, chapters):
    gpu = load_config("gpu.json")
    args = ["-m", "tellio.rendering.group", story, "--chapters", ",".join(map(str, chapters))]
    if gpu.get("ssh"):
        python = gpu["python"]
        interpreter = '"$HOME"/' + shlex.quote(python[2:]) if python.startswith("~/") else shlex.quote(python)
        command = (f"cd {shlex.quote(gpu['root'] + '/src')} && "
                   f"flock -n /tmp/tellio-render.lock {interpreter} {shlex.join(args)}")
        cmd = [*SSH_OPTIONS, gpu["ssh"], command]
    else:
        cmd = [sys.executable, *args]
        if os.name != "nt":
            cmd = ["flock", "-n", "/tmp/tellio-render.lock", *cmd]
    subprocess.run(cmd, cwd=ROOT / "src", check=True)
