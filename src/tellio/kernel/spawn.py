import os
import subprocess
import sys
from pathlib import Path

from tellio.adapters.config import ROOT


def spawn(job_id: int, lock_fd: int, log_dir: Path, argv=None, database=None) -> int:
    """Start `tellio exec <id>` detached. It inherits the job lock; then we drop our copy,
    so the job always has a holder while it runs."""
    log_dir.mkdir(parents=True, exist_ok=True)
    if argv is None:
        argv = [sys.executable, "-u", "-m", "tellio", *(["--database", str(database)] if database else []),
                "exec", str(job_id), "--lock-fd", str(lock_fd)]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH")]))
    try:
        with open(log_dir / f"{job_id}.log", "ab") as log:
            child = subprocess.Popen(argv, cwd=ROOT, env=env, pass_fds=(lock_fd,), stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        os.close(lock_fd)
    return child.pid
