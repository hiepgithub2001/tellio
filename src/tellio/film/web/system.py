"""What runs outside the job queue, for the Studio's Jobs > System tab: Tellio's cron entries (schedule, last
and next run, the tail of their log), its user services, its Chrome containers, and Tellio processes that no
running job started (a manual command, a helper server). Read-only: nothing here starts or stops anything."""

import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

MARK = "tellio"
ERROR = re.compile(r"Traceback|Error\b|error:|FAILED", re.IGNORECASE)
FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def run(args, timeout=5):
    """stdout of a command, or None when it is missing, fails or hangs."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def field_values(text, low, high):
    """The numbers one cron field allows: *, n, a-b, lists and /steps."""
    values = set()
    for part in text.split(","):
        base, _, step = part.partition("/")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = map(int, base.split("-"))
        else:
            start = end = int(base)
        if step and base != "*" and "-" not in base:
            end = high
        values.update(range(start, end + 1, int(step) if step else 1))
    return values


def schedule_matcher(schedule):
    """A function telling whether a datetime is a run time of the five-field schedule."""
    parts = schedule.split()
    minute, hour, day, month, weekday = (field_values(p, lo, hi) for p, (lo, hi) in zip(parts, FIELDS))
    weekday = {d % 7 for d in weekday}
    any_day, any_weekday = parts[2] == "*", parts[4] == "*"

    def matches(t):
        if t.minute not in minute or t.hour not in hour or t.month not in month:
            return False
        on_day, on_weekday = t.day in day, (t.weekday() + 1) % 7 in weekday
        if any_day or any_weekday:   # cron: when both are restricted, either one is enough
            return on_day and on_weekday
        return on_day or on_weekday
    return matches


def nearest_run(schedule, now, direction):
    """The next (direction 1) or last (-1) run time from now, searched minute by minute over 8 days."""
    matches = schedule_matcher(schedule)
    t = now.replace(second=0, microsecond=0) + (timedelta(minutes=1) if direction > 0 else timedelta())
    for _ in range(8 * 24 * 60):
        if matches(t):
            return t
        t += timedelta(minutes=direction)
    return None


def parse_cron(text):
    """Tellio's crontab lines: schedule, command, name (the trailing # comment), working folder and log file."""
    entries = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or MARK not in line:
            continue
        if line.startswith("@"):
            schedule, _, rest = line.partition(" ")
        else:
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            schedule, rest = " ".join(parts[:5]), parts[5]
        command, _, name = rest.partition(" # ")
        folder = re.search(r"\bcd\s+(\S+)", command)
        log = re.search(r">>?\s*(\S+)", command)
        program = re.search(r"\btellio\s+([a-z][\w-]*(?:\s+[a-z][\w-]*)?)", command)
        entries.append({"schedule": schedule, "command": command.strip(), "name": name.strip() or None,
                        "folder": folder.group(1) if folder else None,
                        "log": log.group(1) if log else None,
                        "program": "tellio " + program.group(1) if program else None})
    return entries


def tail(path, lines=6, limit=64 * 1024):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - limit))
        return f.read().decode("utf-8", "replace").splitlines()[-lines:]


def cron_jobs(now=None, crontab=None, processes=()):
    now = now or datetime.now().astimezone()
    entries = parse_cron(run(["crontab", "-l"]) if crontab is None else crontab)
    for e in entries:
        simple = not e["schedule"].startswith("@")
        e["next_run"] = (nxt := simple and nearest_run(e["schedule"], now, 1)) and nxt.isoformat()
        last = simple and nearest_run(e["schedule"], now, -1)
        e["last_scheduled"] = last and last.isoformat()
        e["running"] = bool(e["program"]) and any(e["program"] in p["command"] for p in processes)
        path = e["log"] and Path(e["log"]) if not e["log"] or Path(e["log"]).is_absolute() \
            else Path(e["folder"] or ".") / e["log"]
        e["log_lines"], e["log_written"], e["status"] = [], None, "unknown"
        if path and path.is_file():
            written = datetime.fromtimestamp(path.stat().st_mtime, now.tzinfo)
            e["log_written"] = written.isoformat()
            e["log_lines"] = tail(path)
            # Only output of the last run counts: deploy writes nothing when there is nothing to deploy, so an old
            # traceback at the end of its log is history, not today's state ("quiet").
            current = not last or written >= last - timedelta(minutes=1)
            failed = any(ERROR.search(line) for line in e["log_lines"])
            e["status"] = ("error" if failed else "ok") if current else "quiet"
        elif e["log"]:
            e["status"] = "no log"
        if e["running"]:
            e["status"] = "running"
    return entries


def services():
    """Tellio's user services, as systemctl lists them."""
    out = run(["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--type=service", MARK + "*"])
    if out is None:
        return None
    units = []
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4:
            units.append({"name": parts[0], "load": parts[1], "active": parts[2], "sub": parts[3],
                          "description": parts[4] if len(parts) > 4 else ""})
    return units


def containers():
    """Docker containers whose name holds "tellio" (the Studio and Flow Chrome)."""
    out = run(["docker", "ps", "-a", "--filter", "name=" + MARK, "--format", "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}"])
    if out is None:
        return None
    rows = [line.split("\t") for line in out.splitlines() if line.count("\t") == 3]
    return [{"name": n, "state": s, "status": st, "image": i} for n, s, st, i in rows]


def unit_of(pid):
    """The systemd unit a process runs in (e.g. tellio-film-review.service), or None (cron, a shell)."""
    try:
        text = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    units = re.findall(r"([\w@.-]+\.service)", text)
    units = [u for u in units if not u.startswith(("user@", "session-"))]
    return units[-1] if units else None


def processes(job_pids, own=None):
    """Tellio processes now running; each says which queue job started it, if one did."""
    out = run(["ps", "-eo", "pid=,ppid=,etimes=,args="])
    if out is None:
        return None
    own = own or os.getpid()
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit():
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3])
    found = []
    for pid, (ppid, seconds, args) in table.items():
        if MARK not in args or pid == own or args.startswith("ps "):
            continue
        job, ancestor, seen = None, pid, set()
        while ancestor in table and ancestor not in seen:   # a job's helpers run under its executor
            seen.add(ancestor)
            if ancestor in job_pids:
                job = job_pids[ancestor]
                break
            ancestor = table[ancestor][0]
        command = " ".join(shlex.quote(a) if " " in a else a for a in args.split("\n"))
        found.append({"pid": pid, "seconds": seconds, "command": command[:240], "job": job,
                      "service": None if job else unit_of(pid)})
    found.sort(key=lambda p: (p["job"] is not None, -p["seconds"]))
    return found


def overview(store):
    job_pids = {job.pid: job.id for job in store.all().values() if job.status == "running" and job.pid}
    procs = processes(job_pids)
    return {"checked_at": time.time(), "cron": cron_jobs(processes=procs or ()), "services": services(),
            "containers": containers(), "processes": procs}
