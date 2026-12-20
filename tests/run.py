"""Run every test file (tests/test_*.py), each in its own process, after compiling all the code.

  python tests/run.py              # exit 1 when anything fails
  python tests/run.py --lint       # lint before running tests (NAS deployment)
  python tests/run.py --coverage   # the same under coverage (CI): then `coverage combine` and `coverage report`

CI and `tellio deploy` both run this, so they test the same thing."""

import compileall
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def main(argv):
    if "--lint" in argv:
        result = subprocess.run([sys.executable, "-m", "flake8", "src", "tests"], cwd=REPO)
        if result.returncode:
            print("lint failed", flush=True)
            return 1
        print("lint passed", flush=True)
    coverage = ["-m", "coverage", "run", "--parallel-mode"] if "--coverage" in argv else []
    failed = [] if compileall.compile_dir(REPO / "src", quiet=1) and compileall.compile_dir(REPO / "tests", quiet=1) else ["compile"]
    for test in sorted((REPO / "tests").glob("test_*.py")):
        result = subprocess.run([sys.executable, *coverage, str(test)], cwd=REPO, capture_output=True, text=True)
        out = (result.stdout + result.stderr).strip().splitlines()
        print(f"{'ok  ' if result.returncode == 0 else 'FAIL'} {test.name}: {out[-1] if out else ''}", flush=True)
        if result.returncode:
            failed.append(test.name)
            print("\n".join(out[-40:]))
    print("all tests passed" if not failed else f"failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
