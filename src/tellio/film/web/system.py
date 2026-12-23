"""Read-only NAS scheduler and executor monitoring for Studio Jobs > System."""

import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from tellio.adapters.config import ROOT

FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
# Both the installed entry point and the dispatcher's Python module invocation.
TELLIO = re.compile(r"^(?:(?:\S*/)?python[\d.]*\s+(?:-u\s+)?(?:-m\s+)?\s*)?(?:\S*/)?tellio\s+"
                    r"(?:--database\s+\S+\s+)?([\w-]+)(?:\s+([\w-]+))?")


def run(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def field_values(text, low, high):
    values = set()
    for part in text.split(","):
        base, _, step = part.partition("/")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = map(int, base.split("-"))
        else:
            start = int(base)
            end = high if step else start
        if not low <= start <= end <= high:
            raise ValueError("Invalid cron field")
        values.update(range(start, end + 1, int(step) if step else 1))
    return values


def schedule_matcher(schedule):
    parts = schedule.split()
    if len(parts) != 5:
        raise ValueError("Unsupported cron schedule")
    minute, hour, day, month, weekday = (field_values(p, lo, hi) for p, (lo, hi) in zip(parts, FIELDS))
    weekday = {d % 7 for d in weekday}
    any_day, any_weekday = parts[2].startswith("*"), parts[4].startswith("*")

    def matches(at):
        if at.minute not in minute or at.hour not in hour or at.month not in month:
            return False
        on_day, on_weekday = at.day in day, (at.weekday() + 1) % 7 in weekday
        return (on_day and on_weekday) if any_day or any_weekday else (on_day or on_weekday)
    return matches


def nearest_run(schedule, now, direction):
    """Estimate an adjacent scheduled time for the NAS's recurring cron entries."""
    try:
        matches = schedule_matcher(schedule)
    except ValueError:
        return None
    at = now.replace(second=0, microsecond=0) + (timedelta(minutes=1) if direction > 0 else timedelta())
    for _ in range(8 * 24 * 60):
        if matches(at):
            return at.timestamp()
        at += timedelta(minutes=direction)
    return None


def program(args):
    """Recognize Tellio's entry points; return only the operation and safe identifiers."""
    match = TELLIO.match(args)
    if not match:
        return None
    kind, argument = match.groups()
    if kind == "exec" and argument and argument.isdigit():
        return f"tellio exec {argument}"
    if kind == "film" and argument in ("serve", "maintain"):
        return f"tellio film {argument}"
    return f"tellio {kind}"


def process_table():
    output = run(["ps", "-eo", "pid=,ppid=,etimes=,stat=,comm=,args="])
    if output is None:
        return None
    table = {}
    for line in output.splitlines():
        parts = line.split(None, 5)
        if len(parts) != 6 or not parts[0].isdigit():
            continue
        pid, parent, seconds, state, name, args = parts
        # Linux zombies still have a PID but no running executor.
        if state.startswith("Z"):
            continue
        table[int(pid)] = {"pid": int(pid), "parent": int(parent), "seconds": int(seconds),
                           "name": name, "program": program(args)}
    return table


def ancestors(pid, table):
    seen = set()
    while pid in table and pid not in seen:
        seen.add(pid)
        yield pid
        pid = table[pid]["parent"]


def cron_jobs(table, now=None, crontab=None):
    now = now or datetime.now()
    content = run(["crontab", "-l"]) if crontab is None else crontab
    if content is None:
        return None
    entries = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1 if line.startswith("@") else 5)
        if len(parts) not in (2, 6):
            continue
        schedule, command = " ".join(parts[:-1]), parts[-1]
        command, _, label = command.partition(" # ")
        match = re.search(r"(?:^|\s)((?:\S*/)?tellio\s+[^;&|>]+)", command)
        operation = program(match.group(1)) if match else None
        if not operation:
            continue
        log = re.search(r">>?\s*([^\s>&]+)", command)
        folder = re.search(r"\bcd\s+(\S+)", command)
        written = None
        if log:
            path = Path(log.group(1))
            if not path.is_absolute():
                path = Path(folder.group(1)) / path if folder else ROOT / path
            try:
                written = path.stat().st_mtime
            except OSError:
                pass
        # A dispatch may also be started manually or after a job finishes. Only
        # a process descended from cron counts as an active cron invocation.
        running = None if table is None else [
            p["pid"] for p in table.values() if p["program"] == operation
            and any(table[parent]["name"] in ("cron", "crond") for parent in ancestors(p["pid"], table))]
        entries.append({"name": label.strip() or operation, "program": operation, "schedule": schedule,
                        "last_scheduled": nearest_run(schedule, now, -1), "next_run": nearest_run(schedule, now, 1),
                        "log_written": written, "running_pids": running})
    return entries


def job_processes(jobs, table):
    """Correlate running SQL rows with actual executors and their Unix descendants."""
    running = [job for job in jobs.values() if job.status == "running"]
    workers = []
    roots = {}
    for job in running:
        process = table.get(job.pid) if table is not None and job.pid else None
        # PID reuse must not make an unrelated OS process appear as this worker.
        if process and process["program"] == f"tellio exec {job.id}":
            roots[job.pid] = job.id
    descendants = {job.id: [] for job in running}
    other = []
    for pid, process in (table or {}).items():
        owner = next((roots[parent] for parent in ancestors(pid, table) if parent in roots), None)
        item = {**process, "command": process["program"] or process["name"]}
        if owner is not None:
            descendants[owner].append(item)
        elif process["program"]:
            other.append(item)
    for job in running:
        status = ("unknown" if table is None else "running" if job.pid in roots else
                  "starting" if not job.pid else "missing")
        workers.append({"id": job.id, "kind": job.kind, "story": job.payload.get("story"),
                        "episode": job.payload.get("episode"), "scene": job.payload.get("scene"),
                        "shot": job.payload.get("shot"), "started_at": job.started_at,
                        "pid": job.pid, "status": status, "processes": descendants[job.id]})
    return workers, other if table is not None else None


def overview(store):
    table = process_table()
    workers, other = job_processes(store.all(), table)
    return {"checked_at": time.time(), "cron": cron_jobs(table), "workers": workers, "processes": other}
