"""NAS scheduler and Unix worker monitoring in Studio."""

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


class SystemTests(unittest.TestCase):
    def test_scheduled_cron_and_live_cron_ancestry(self):
        now = datetime(2026, 12, 23, 3, 17, 30)
        crontab = ("*/2 * * * * cd /mnt/ssd/tellio && PYTHONUNBUFFERED=1 .venv/bin/tellio dispatch "
                   ">> logs/dispatch.log 2>&1 # tellio-dispatch\n"
                   "15 3 * * * cd /mnt/ssd/tellio && .venv/bin/tellio film maintain # tellio-maintenance\n"
                   "0 5 * * * /usr/bin/other\n")
        ps = ("1 0 100 S cron /usr/sbin/cron -f\n"
              "2 1 1 S sh /bin/sh -c .venv/bin/tellio dispatch\n"
              "3 2 1 S python /x/.venv/bin/python /x/.venv/bin/tellio dispatch\n"
              "4 0 1 S python /x/.venv/bin/python -u -m tellio dispatch\n")
        with patch.object(system, "run", return_value=ps):
            table = system.process_table()
        rows = system.cron_jobs(table, now=now, crontab=crontab)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["program"], "tellio dispatch")
        self.assertEqual(rows[0]["running_pids"], [3])
        self.assertEqual(rows[0]["last_scheduled"], datetime(2026, 12, 23, 3, 16).timestamp())
        self.assertEqual(rows[0]["next_run"], datetime(2026, 12, 23, 3, 18).timestamp())
        self.assertEqual(rows[1]["next_run"], datetime(2026, 12, 24, 3, 15).timestamp())
        self.assertIsNone(system.nearest_run("@reboot", now, 1))
        self.assertEqual(system.cron_jobs(None, now=now, crontab=crontab)[0]["running_pids"], None)

    def test_running_sql_worker_and_children_and_missing_executor(self):
        with tempfile.TemporaryDirectory() as root, JobStore(Path(root) / "jobs.sqlite3") as store:
            for pid in (10, 13, 14, None):
                jid, _ = store.add("film_clip", {"story": "quan-than"})
                self.assertTrue(store.claim(jid))
                store.set_pid(jid, pid)
            ps = ("10 1 20 S python3 /x/.venv/bin/python3 -u -m tellio --database db exec 1 --lock-fd 5\n"
                  "11 10 15 S ffmpeg ffmpeg -i input.mp4 output.mp4\n"
                  "12 11 10 S ssh ssh remote command not for display\n"
                  "13 1 10 S python /x/.venv/bin/python -m tellio exec 999\n"
                  "14 1 10 Z python [python] <defunct>\n"
                  "15 1 10 S tellio /x/.venv/bin/tellio film serve\n")
            with patch.object(system, "run", return_value=ps):
                table = system.process_table()
            workers, other = system.job_processes(store.all(), table)
            self.assertEqual([w["status"] for w in workers], ["running", "missing", "missing", "starting"])
            self.assertEqual([p["pid"] for p in workers[0]["processes"]], [10, 11, 12])
            self.assertEqual(workers[0]["processes"][2]["command"], "ssh")
            self.assertEqual([p["pid"] for p in other], [13, 15])
            workers, other = system.job_processes(store.all(), None)
            self.assertTrue(all(w["status"] == "unknown" for w in workers))
            self.assertIsNone(other)

    def test_owner_only_system_api(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / "jobs.sqlite3"
            JobStore(database).close()
            client = TestClient(create_app(Path(root), database, "owner@example.test"))
            self.assertEqual(client.get("/api/jobs/system").status_code, 403)
            with patch.object(system, "run", return_value=None):
                response = client.get("/api/jobs/system", headers={"Tailscale-User-Login": "owner@example.test"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.json()["workers"], [])
            self.assertIsNone(response.json()["cron"])
            self.assertIsNone(response.json()["processes"])


if __name__ == "__main__":
    unittest.main()
