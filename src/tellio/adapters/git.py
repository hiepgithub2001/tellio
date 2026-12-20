"""Git, for deploying: the checkout's state, fetching, a temporary checkout of another commit."""

import subprocess


def run(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def branch(repo):
    return run(repo, "branch", "--show-current")


def dirty(repo):
    """Changed tracked files (untracked files do not block a fast-forward)."""
    return run(repo, "status", "--porcelain", "--untracked-files=no").splitlines()


def fetch(repo, remote="origin"):
    run(repo, "fetch", "--quiet", remote)


def rev(repo, ref):
    return run(repo, "rev-parse", ref)


def is_ancestor(repo, older, newer):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer]).returncode == 0


def changed_files(repo, older, newer):
    return run(repo, "diff", "--name-only", older, newer).splitlines()


def count(repo, older, newer):
    return int(run(repo, "rev-list", "--count", f"{older}..{newer}"))


def add_worktree(repo, path, commit):
    run(repo, "worktree", "add", "--detach", "--quiet", str(path), commit)


def remove_worktree(repo, path):
    run(repo, "worktree", "remove", "--force", str(path))


def fast_forward(repo, commit):
    run(repo, "merge", "--ff-only", "--quiet", commit)
