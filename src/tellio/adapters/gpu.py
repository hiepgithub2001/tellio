"""The GPU PC: wake it, run work there over SSH under a lock, probe its free memory, check its locks."""

import hashlib
import os
import shlex
import socket
import subprocess
import sys

from tellio.adapters.config import ROOT, load_config

SSH_OPTIONS = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
RENDER_LOCK = "/tmp/tellio-render.lock"
Failed = subprocess.CalledProcessError  # a command on the GPU PC exited non-zero


def available(connect_timeout=15):
    """The GPU PC answers SSH (always True when gpu.json names no host)."""
    gpu = load_config("gpu.json")
    if not gpu.get("ssh"):
        return True
    try:
        return subprocess.run([*SSH_OPTIONS, "-o", f"ConnectTimeout={connect_timeout}", gpu["ssh"], "true"],
                              timeout=connect_timeout + 5,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def wake(mac):
    """Send the Wake-on-LAN magic packet: 6 x FF, then the PC's MAC 16 times, as a UDP broadcast.
    Only a machine on the same home network can send it (the NAS), not one over Tailscale."""
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in ("255.255.255.255", "192.168.31.255"):  # all networks, and the home network itself
            s.sendto(b"\xff" * 6 + raw * 16, (addr, 9))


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
    args = ["-m", "tellio.shared.render_missing", story, "--chapters", ",".join(map(str, chapters))]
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


def job_lock(kind, job_id):
    """The lock a GPU job holds on the GPU PC while it runs; free means no earlier run is alive."""
    return f"/tmp/tellio-{kind}-{job_id}.lock"


def _remote(command):
    """argv that runs a shell command on the GPU PC, or here when gpu.json names no ssh host."""
    gpu = load_config("gpu.json")
    if gpu.get("ssh"):
        return [*SSH_OPTIONS, gpu["ssh"], command]
    return ["sh", "-c", command]


def _python(path):
    return '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def run_module(module, args, lock, python=None, path=None, check=True):
    """Run `python -u -m module args` in the project's src folder on the GPU PC, holding `lock`.
    The lock is taken without waiting: a second run of the same job fails at once.
    `path` is put in front of PATH (whisper's venv brings its own ffmpeg and yt-dlp)."""
    gpu = load_config("gpu.json")
    root = gpu.get("root") or str(ROOT)
    prefix = f"PATH={_python(path)}:\"$PATH\" " if path else ""
    command = (f"cd {shlex.quote(root + '/src')} && {prefix}flock -n {shlex.quote(lock)} "
               f"{_python(python or gpu.get('python') or sys.executable)} -u -m {shlex.join([module, *map(str, args)])}")
    return subprocess.run(_remote(command), check=check).returncode


def lock_free(lock):
    """True when nothing on the GPU PC holds `lock`; False when held or unreachable."""
    try:
        return subprocess.run(_remote(f"flock -n {shlex.quote(lock)} true"), timeout=20,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_python(code, args, lock=None):
    """Run `python -c code args` in the project's src folder on the GPU PC, holding `lock` if given."""
    gpu = load_config("gpu.json")
    root = gpu.get("root") or str(ROOT)
    held = f"flock -n {shlex.quote(lock)} " if lock else ""
    command = (f"cd {shlex.quote(root + '/src')} && {held}"
               f"{_python(gpu.get('python') or sys.executable)} -c {shlex.quote(code)} {shlex.join(map(str, args))}")
    subprocess.run(_remote(command), check=True)
