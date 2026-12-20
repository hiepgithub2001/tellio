"""tellio deploy against real temporary git repositories: an origin, the deployed checkout, a second clone that pushes.
Run: .venv/bin/python tests/test_deploy.py"""

import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio import deploy as deploying  # noqa: E402
from tellio.adapters import git  # noqa: E402
from tellio.kernel.locks import try_lock  # noqa: E402


def sh(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main",
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin, self.here, self.other, self.state = root / "origin.git", root / "here", root / "other", root / "state"
        sh(root, "init", "--bare", "-q", str(self.origin))
        sh(root, "clone", "-q", str(self.origin), str(self.other))
        (self.other / "a.txt").write_text("1\n")
        sh(self.other, "add", ".")
        sh(self.other, "commit", "-qm", "first")
        sh(self.other, "push", "-q", "origin", "main")
        sh(root, "clone", "-q", str(self.origin), str(self.here))
        self.tested = []

    def tearDown(self):
        self.tmp.cleanup()

    def push(self, name="a.txt", text="2\n"):
        (self.other / name).write_text(text)
        sh(self.other, "add", ".")
        sh(self.other, "commit", "-qm", f"change {name}")
        sh(self.other, "push", "-q", "origin", "main")
        return git.rev(self.other, "HEAD")

    def deploy(self, passed=True):
        def tests(repo, commit):
            self.tested.append(commit)
            return passed, "failed: test_x.py"
        return deploying.deploy(self.here, self.state, tests, self.state / "dispatch.lock")

    def test_nothing_new(self):
        self.assertIsNone(self.deploy())
        self.assertEqual(self.tested, [])

    def test_fast_forwards_after_tests_pass(self):
        new = self.push()
        line = self.deploy()
        self.assertTrue(line.startswith("deployed"), line)
        self.assertIn("(1 commit)", line)
        self.assertEqual((git.rev(self.here, "HEAD"), self.tested), (new, [new]))
        self.assertEqual((self.here / "a.txt").read_text(), "2\n")

    def test_failing_tests_keep_the_old_code_and_are_not_rerun(self):
        old, new = git.rev(self.here, "HEAD"), self.push()
        self.assertIn("tests failed", self.deploy(passed=False))
        self.assertEqual(git.rev(self.here, "HEAD"), old)
        self.assertIn("waiting for a newer commit", self.deploy(passed=False))
        self.assertEqual(self.tested, [new])
        newer = self.push(text="3\n")
        self.assertTrue(self.deploy().startswith("deployed"))
        self.assertEqual(self.tested, [new, newer])

    def test_local_changes_block(self):
        self.push()
        (self.here / "a.txt").write_text("edited here\n")
        self.assertIn("changed tracked files", self.deploy())
        self.assertEqual(self.tested, [])

    def test_untracked_files_do_not_block(self):
        self.push()
        (self.here / "notes.txt").write_text("mine\n")
        self.assertTrue(self.deploy().startswith("deployed"))

    def test_unpushed_commit_blocks(self):
        self.push()
        (self.here / "b.txt").write_text("x\n")
        sh(self.here, "add", ".")
        sh(self.here, "commit", "-qm", "local")
        self.assertIn("commits origin/main lacks", self.deploy())

    def test_other_branch_blocks(self):
        sh(self.here, "checkout", "-qb", "work")
        self.assertIn("not main", self.deploy())

    def test_dependency_change_needs_a_hand(self):
        self.push("requirements.txt", "numpy\n")
        self.assertIn("requirements.txt changed", self.deploy())
        self.assertEqual(self.tested, [])

    def test_development_dependency_change_needs_a_hand(self):
        self.push("requirements-dev.txt", "flake8==7.3.0\n")
        self.assertIn("requirements-dev.txt changed", self.deploy())
        self.assertEqual(self.tested, [])

    def test_waits_for_a_running_tick(self):
        self.push()
        self.state.mkdir()
        fd = try_lock(self.state / "dispatch.lock")
        try:
            self.assertIn("tick is running", self.deploy())
        finally:
            import os
            os.close(fd)
        self.assertTrue(self.deploy().startswith("deployed"))

    def test_real_test_run_in_a_temporary_checkout(self):
        (self.other / "tests").mkdir()
        (self.other / "tests" / "run.py").write_text(
            "import sys\nassert '--lint' in sys.argv\nprint('all tests passed')\n"
        )
        new = self.push()
        git.fetch(self.here)
        passed, output = deploying.run_tests(self.here, new)
        self.assertEqual((passed, output), (True, "all tests passed"))
        self.assertEqual(git.run(self.here, "worktree", "list").count("\n"), 0)  # the temporary checkout is gone


class LogTests(unittest.TestCase):
    def test_a_repeated_skip_is_logged_once(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmp:
            lines = iter(["skip: x", "skip: x", None, "deployed a -> b", "skip: x"])
            out = io.StringIO()
            with patch.object(deploying.paths, "STATE", Path(tmp)), patch.object(deploying, "deploy", lambda: next(lines)), \
                    redirect_stdout(out):
                for _ in range(5):
                    deploying.main()
        self.assertEqual([line.split(" UTC ")[1] for line in out.getvalue().splitlines()],
                         ["skip: x", "deployed a -> b", "skip: x"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
