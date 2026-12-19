"""Execute audiobook renders on the configured GPU worker."""

import hashlib
import os
import shlex
import subprocess
import sys

from tellio.core.config import ROOT, load_config

SSH_OPTIONS = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
RENDER_LOCK = "/tmp/tellio-render.lock"


def available():
    gpu = load_config("gpu.json")
    if not gpu.get("ssh"):
        return True
    try:
        return subprocess.run([*SSH_OPTIONS, gpu["ssh"], "true"], timeout=20,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def resources():
    """Return free VRAM and available RAM in GiB; None if the GPU PC is unreachable."""
    gpu = load_config("gpu.json")
    query = "--query-gpu=memory.free --format=csv,noheader,nounits -i 0"
    probe = ("awk '/^MemAvailable:/ {print $2}' /proc/meminfo; "
             f"if command -v nvidia-smi >/dev/null; then nvidia-smi {query}; "
             f"elif test -x /usr/lib/wsl/lib/nvidia-smi; then /usr/lib/wsl/lib/nvidia-smi {query}; "
             "else echo 0; fi")
    probe_command = ["flock", "-s", "-n", RENDER_LOCK, "sh", "-c", probe]
    if gpu.get("ssh"):
        cmd = [*SSH_OPTIONS, gpu["ssh"], shlex.join(probe_command)]
    elif os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-Command",
               "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory; "
               f"if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {{ nvidia-smi {query} }} else {{ 0 }}"]
    else:
        cmd = probe_command
    try:
        result = subprocess.run(cmd, timeout=20, capture_output=True, text=True, check=True)
        ram_kib, vram_mib = map(float, result.stdout.split())
        return vram_mib / 1024, ram_kib / (1024 * 1024)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def render_locks(story, chapters):
    """Queued groups share the GPU lock; a particular group is exclusive."""
    key = hashlib.sha256(f"{story}:{','.join(map(str, chapters))}".encode()).hexdigest()[:24]
    return ["flock", "-s", "-n", RENDER_LOCK, "flock", "-n", f"/tmp/tellio-render-{key}.lock"]


def task_idle(story, chapters):
    """Check whether a remote renderer from an interrupted SSH session is still alive."""
    gpu = load_config("gpu.json")
    if not gpu.get("ssh") and os.name == "nt":
        return True
    command = [*render_locks(story, chapters), "true"]
    cmd = [*SSH_OPTIONS, gpu["ssh"], shlex.join(command)] if gpu.get("ssh") else command
    try:
        return subprocess.run(cmd, timeout=20, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def render(story, chapters, concurrent=False):
    gpu = load_config("gpu.json")
    args = ["-m", "tellio.rendering.group", story, "--chapters", ",".join(map(str, chapters))]
    locks = render_locks(story, chapters) if concurrent else ["flock", "-n", RENDER_LOCK]
    if gpu.get("ssh"):
        python = gpu["python"]
        interpreter = '"$HOME"/' + shlex.quote(python[2:]) if python.startswith("~/") else shlex.quote(python)
        command = (f"cd {shlex.quote(gpu['root'] + '/src')} && "
                   f"{shlex.join(locks)} {interpreter} {shlex.join(args)}")
        cmd = [*SSH_OPTIONS, gpu["ssh"], command]
    else:
        cmd = [sys.executable, *args]
        if os.name != "nt":
            cmd = [*locks, *cmd]
    subprocess.run(cmd, cwd=ROOT / "src", check=True)


def render_task(story, chapters):
    render(story, chapters, concurrent=True)
