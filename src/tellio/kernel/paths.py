"""Where the kernel keeps its state on the NAS."""

from tellio.adapters.config import ROOT

STATE = ROOT / "state"
DATABASE = STATE / "jobs.sqlite3"
LOCKS = STATE / "jobs"                  # one flock file per job: held while its executor lives
DISPATCH_LOCK = STATE / "dispatch.lock"  # one tick at a time
LOGS = ROOT / "logs" / "jobs"           # one log per job
DISPATCH_LOG = ROOT / "logs" / "dispatch.log"  # every tick: from cron, and right after a job is done
