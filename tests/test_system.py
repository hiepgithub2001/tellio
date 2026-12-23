"""Jobs > System in the Studio: cron entries, services, containers and processes outside the job queue."""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402
from tellio.film.web import system  # noqa: E402
from tellio.film.web.app import create_app  # noqa: E402
from tellio.kernel.store import JobStore  # noqa: E402

CRONTAB = """# m h dom mon dow command
*/5 * * * * cd {root} && .venv/bin/tellio deploy >> logs/deploy.log 2>&1 # tellio-deploy
15 3 * * * cd {root} && .venv/bin/tellio film maintain >> logs/film-maintenance.log 2>&1 # tellio-film-maintenance
*/2 * * * * cd {root} && .venv/bin/tellio dispatch >> logs/dispatch.log 2>&1 # tellio-dispatch
0 4 * * * /usr/bin/backup.sh
"""


class SystemTests(unittest.TestCase):
    def test_cron_schedules(self):
        now = datetime(2026, 12, 23, 3, 17, 30)
        self.assertEqual(system.nearest_run("*/2 * * * *", now, 1), datetime(2026, 12, 23, 3, 18))
        self.assertEqual(system.nearest_run("*/2 * * * *", now, -1), datetime(2026, 12, 23, 3, 16))
        self.assertEqual(system.nearest_run("15 3 * * *", now, 1), datetime(2026, 12, 24, 3, 15))
        self.assertEqual(system.nearest_run("0 9 * * 1-5", now, 1), datetime(2026, 12, 23, 9, 0))   # Wednesday
        self.assertEqual(system.nearest_run("0 9 * * 0", now, 1), datetime(2026, 12, 27, 9, 0))     # Sunday
        self.assertEqual(system.field_values("10-20/5", 0, 59), {10, 15, 20})
        self.assertEqual(system.field_values("5/20", 0, 59), {5, 25, 45})

    def test_cron_entries_with_their_logs(self):
        with tempfile.TemporaryDirectory() as root:
            logs = Path(root) / "logs"
            logs.mkdir()
            now = datetime(2026, 12, 23, 3, 17, 30)
            stamp = lambda t: os.utime(logs / name, (t.timestamp(), t.timestamp()))  # noqa: E731
            for name, text, written in (
                    ("dispatch.log", "tick\nwait job 5\n", datetime(2026, 12, 23, 3, 16, 1)),
                    ("deploy.log", "Traceback (most recent call last):\nNameError: x\n", datetime(2026, 12, 21, 8, 15)),
                    ("film-maintenance.log", "Error: disk full\n", datetime(2026, 12, 23, 3, 15, 2))):
                (logs / name).write_text(text)
                stamp(written)
            procs = [{"command": f"/x/.venv/bin/python3 {root}/.venv/bin/tellio dispatch", "job": None}]
            entries = {e["name"]: e for e in system.cron_jobs(now, CRONTAB.format(root=root), procs)}
        self.assertEqual(set(entries), {"tellio-deploy", "tellio-film-maintenance", "tellio-dispatch"})   # not backup
        self.assertEqual(entries["tellio-dispatch"]["status"], "running")
        self.assertEqual(entries["tellio-dispatch"]["next_run"], "2026-12-23T03:18:00")
        self.assertEqual(entries["tellio-dispatch"]["log_lines"], ["tick", "wait job 5"])
        # An old traceback in a log that writes only when it acts is history, not today's state.
        self.assertEqual(entries["tellio-deploy"]["status"], "quiet")
        self.assertEqual(entries["tellio-film-maintenance"]["status"], "error")
        self.assertEqual(entries["tellio-deploy"]["program"], "tellio deploy")
        # Without a given time, times carry the NAS's zone: a browser in Vietnam (+7) must not read UTC as local.
        live = system.cron_jobs(crontab="*/2 * * * * tellio dispatch # tellio-dispatch\n")
        self.assertRegex(live[0]["next_run"], r"[+-]\d\d:\d\d$")

    def test_processes_name_the_job_that_started_them(self):
        ps = ("  10     1  500 /x/.venv/bin/tellio --database db exec 7\n"
              "  11    10  400 /x/tellio/.venv/playwright/driver/node cli.js run-driver\n"
              "  12     1 9000 /x/.venv/bin/python -c tellio helper server\n"
              "  13     1   20 /usr/bin/sshd\n"
              "  14     1    5 /x/.venv/bin/tellio film serve\n")
        with patch.object(system, "run", return_value=ps):
            found = {p["pid"]: p for p in system.processes({10: 7}, own=14)}
        self.assertEqual(set(found), {10, 11, 12})   # not sshd, not the server itself
        self.assertEqual((found[10]["job"], found[11]["job"], found[12]["job"]), (7, 7, None))
        self.assertEqual(next(iter(found)), 12)       # outside the queue first
        self.assertIsNone(found[10]["service"])
        self.assertIsNone(system.unit_of(-1))
        self.assertEqual(system.unit_of(os.getpid()) is None or system.unit_of(os.getpid()).endswith(".service"), True)

    def test_missing_tools_are_reported_not_raised(self):
        with patch.object(system, "run", return_value=None):
            self.assertIsNone(system.services())
            self.assertIsNone(system.containers())
            self.assertIsNone(system.processes({}))
        units = "tellio-film-review.service loaded active running Tellio private film review\n"
        with patch.object(system, "run", return_value=units):
            self.assertEqual(system.services()[0]["description"], "Tellio private film review")
        with patch.object(system, "run", return_value="tellio-flow-chrome\trunning\tUp 2 days\tchrome:latest\n"):
            self.assertEqual(system.containers(), [{"name": "tellio-flow-chrome", "state": "running",
                                                   "status": "Up 2 days", "image": "chrome:latest"}])
        self.assertIsNone(system.run(["/nonexistent/command"]))

    def test_the_api_needs_the_owner(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / "jobs.sqlite3"
            JobStore(database).close()
            client = TestClient(create_app(Path(root), database, "owner@example.test"))
            self.assertEqual(client.get("/api/jobs/system").status_code, 403)
            with patch.object(system, "run", return_value=None):
                body = client.get("/api/jobs/system", headers={"Tailscale-User-Login": "owner@example.test"}).json()
        self.assertEqual(body["cron"], [])
        self.assertIsNone(body["services"])
        self.assertIn("checked_at", body)


if __name__ == "__main__":
    unittest.main()
