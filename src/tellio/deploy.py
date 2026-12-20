"""Deploy: bring this checkout up to origin/main once lint and tests pass on that commit.

The NAS runs Tellio from this checkout, and the GPU PC uses the same folder over NFS, so
updating the checkout deploys both. Cron runs `tellio deploy` every 5 minutes. It changes
nothing when this checkout is not on main, has changed tracked files or commits origin
lacks, when requirements files or pyproject.toml changed (install dependencies by hand),
or when checks fail on the new commit (that commit is not tested again; a newer one is).
"""

import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from tellio.adapters import git
from tellio.adapters.config import ROOT
from tellio.kernel import paths
from tellio.kernel.locks import try_lock

DEPENDENCIES = ("requirements.txt", "requirements-dev.txt", "pyproject.toml")


def run_tests(repo, commit):
    """(passed, the end of the output) for `tests/run.py` in a temporary checkout of commit."""
    with tempfile.TemporaryDirectory(prefix="tellio-deploy-") as tmp:
        tree = Path(tmp) / "tree"
        git.add_worktree(repo, tree, commit)
        try:
            env = {k: v for k, v in os.environ.items() if k != "TELLIO_ROOT"}  # never the live folder
            env["PYTHONPATH"] = str(tree / "src")
            result = subprocess.run([sys.executable, "tests/run.py", "--lint"], cwd=tree, env=env,
                                    capture_output=True, text=True, timeout=900)
            return result.returncode == 0, (result.stdout + result.stderr).strip()[-2000:]
        finally:
            git.remove_worktree(repo, tree)


def deploy(repo=ROOT, state=paths.STATE, tests=run_tests, lock=paths.DISPATCH_LOCK):
    """One check: a line saying what happened, or None when there is nothing new."""
    if git.branch(repo) != "main":
        return f"skip: the checkout is on {git.branch(repo) or 'a detached commit'}, not main"
    if git.dirty(repo):
        return "skip: changed tracked files in the checkout: commit and push them, or discard them"
    git.fetch(repo)
    here, there = git.rev(repo, "HEAD"), git.rev(repo, "origin/main")
    if here == there:
        return None
    if not git.is_ancestor(repo, here, there):
        return f"skip: the checkout has commits origin/main lacks ({here[:7]}): push them first"
    changed = [f for f in git.changed_files(repo, here, there) if f in DEPENDENCIES]
    if changed:
        return (f"skip: {', '.join(changed)} changed in {there[:7]}: install the dependencies, "
                f"then git merge --ff-only origin/main")
    failed = Path(state) / "deploy-failed"
    if failed.is_file() and failed.read_text().strip() == there:
        return f"skip: tests failed on {there[:7]}; waiting for a newer commit"
    passed, output = tests(repo, there)
    if not passed:
        failed.parent.mkdir(parents=True, exist_ok=True)
        failed.write_text(there + "\n")
        return f"skip: tests failed on {there[:7]}, so it is not deployed:\n{output}"
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    fd = try_lock(lock)  # no dispatcher tick imports code while files change
    if fd is None:
        return "skip: a dispatcher tick is running; the next check deploys"
    try:
        n = git.count(repo, here, there)
        git.fast_forward(repo, there)
    finally:
        os.close(fd)
    return f"deployed {here[:7]} -> {there[:7]} ({n} commit{'s' if n != 1 else ''}), tests passed"


def main():
    """One check, logged when something happened; the same skip is logged once, not every 5 minutes."""
    line = deploy()
    last = paths.STATE / "deploy-last"
    if not line or (line.startswith("skip") and last.is_file() and last.read_text() == line):
        return
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC {line}", flush=True)
    last.parent.mkdir(parents=True, exist_ok=True)
    last.write_text(line)
