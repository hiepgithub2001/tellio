"""Unified command line for the pipeline and the NAS job dispatcher."""

import argparse
import os
import runpy
import sys
import time
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from tellio.kernel import paths
from tellio.kernel.clock import now


COMMANDS = {
    "fetch-truyenfull": "tellio.kinds.fetch_truyenfull.truyenfull",
    "fetch-youtube-video": "tellio.kinds.fetch_youtube.video",
    "fetch-youtube-playlist": "tellio.kinds.fetch_youtube.playlist",
    "import-pdf": "tellio.kinds.import_pdf.pdf",
    "transcribe": "tellio.kinds.whisper_subtitles.whisper",
    "clean": "tellio.shared.clean",
    "split": "tellio.shared.split",
    "voice": "tellio.shared.voice",
    "join": "tellio.shared.join",
    "package": "tellio.shared.package",
    "render": "tellio.shared.render",
    "upload": "tellio.kinds.youtube_upload.uploader",
    "publish": "tellio.kinds.youtube_upload.publish",
    "join-book": "tellio.kinds.youtube_upload.join_book",
    "dub": "tellio.kinds.film_dubbing.pipeline",
    "dub-script": "tellio.kinds.film_dubbing.script",
    "dub-place": "tellio.kinds.film_dubbing.place",
    "dub-mix": "tellio.kinds.film_dubbing.mix",
}


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if timestamp else "-"


def _label(job):
    p = job.payload
    if "story" in p and p.get("chapters"):
        first, last = p["chapters"][0], p["chapters"][-1]
        return f"{p['story']} {first}" + (f"-{last}" if last != first else "")
    return json.dumps(p, ensure_ascii=False)[:60]


def _kinds():
    from tellio.kernel import config
    from tellio.kernel.registry import load_kinds
    probes, kinds = config.load()
    load_kinds(kinds)
    return probes, kinds


def _dispatch(store, wait=0, only=None, dry_run=False, jobs=None):
    from tellio.kernel import resources
    from tellio.kernel.dispatcher import tick
    probes, kinds = _kinds()
    if only:
        only = {k.strip() for part in only for k in part.split(",") if k.strip()}
        if unknown := sorted(only - set(kinds)):
            raise ValueError(f"unknown kind {', '.join(unknown)}; configured: {', '.join(sorted(kinds))}")
    tick(store, kinds, resources.from_config(probes), wait=wait, only=only or None, dry_run=dry_run,
         jobs=set(jobs) if jobs else None)


def _exec(store, args):
    from tellio.kernel.executor import execute
    _, kinds = _kinds()
    # args.lock_fd is the job lock inherited from the dispatcher: it stays open until we exit, or until
    # a retry lets it go to tick when it is due.
    execute(store, kinds, args.id, after_done=lambda: _tick_now(store),
            after_retry=lambda at: _tick_when_due(store, at, args.lock_fd))


RETRY_TICK_MAX = 30 * 60


def _tick_when_due(store, at, lock_fd, sleep=time.sleep):
    """After a Retry, tick when it is due, so the queue does not wait for the hourly cron. Retries due
    in more than 30 minutes are left to cron. The job lock is let go first: the tick must claim it."""
    from tellio.kernel.config import auto_start
    delay = at - now()
    if delay > RETRY_TICK_MAX or not auto_start():
        return
    if lock_fd is not None:
        os.close(lock_fd)
    sleep(max(0.0, delay) + 1)
    _tick_now(store, "after a retry is due:")


def _tick_now(store, why="after a job ends:"):
    """A tick right after a job is done, logged with cron's ticks. It shares cron's lock and waits
    up to 60 s for it, so a cron tick that listed jobs before this Done cannot leave them for an hour.
    None when jobs.json "auto_start" is false: the next jobs stay pending."""
    from tellio.kernel.config import auto_start
    if not auto_start():
        return
    from contextlib import redirect_stdout
    paths.DISPATCH_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(paths.DISPATCH_LOG, "a", encoding="utf-8") as log, redirect_stdout(log):
        print(why, flush=True)
        _dispatch(store, wait=60)


def _jobs(store, args):
    action = args.action
    if action == "list":
        for job in store.all().values():
            if (args.kind and job.kind != args.kind) or (args.status and job.status != args.status) or \
                    (args.story and job.payload.get("story") != args.story):
                continue
            wait = f" after={_utc(job.run_after)}" if job.run_after else ""
            deps = f" needs={','.join(map(str, job.depends_on))}" if job.depends_on else ""
            print(f"{job.id:5} {job.kind:18} {job.status:8} p{job.priority:<3} {_label(job):40} "
                  f"tries={job.attempts}{wait}{deps}")
            for line in (job.blocked_reason and f"waits: {job.blocked_reason}", job.last_error):
                if line:
                    print(f"      {line[:300]}")
    elif action == "status":
        counts = Counter((j.kind, j.payload.get("story", "-"), j.status) for j in store.all().values()
                         if not args.story or j.payload.get("story") == args.story)
        for (kind, story, status), count in sorted(counts.items()):
            print(f"{kind:18} {story:30} {status:8} {count:5}")
    elif action == "add":
        payload = json.loads(args.payload)
        depends = [int(d) for d in args.depends_on.split(",") if d] if args.depends_on else []
        job_id, new = store.add(args.kind, payload, priority=args.priority, depends_on=depends, key=args.key)
        print(f"Added job {job_id}." if new else f"Job {job_id} has key {args.key} already.")
    elif action == "plan":
        from tellio.adapters.storage import parse_chapters
        from tellio.kinds.youtube_upload.plan import add_groups, plan_story, taken_chapters
        numbers = parse_chapters(args.chapters, args.story) if args.chapters else None
        groups = plan_story(args.story, args.group, numbers, taken_chapters(store, args.story))
        for state, count in sorted(Counter(g.state for g in groups).items()):
            print(f"{state}: {count} video(s)")
        if args.dry_run:
            print(f"Would add jobs for {len(groups)} video(s) ({sum(len(g.chapters) for g in groups)} chapters).")
            return
        added = add_groups(store, groups, args.priority)
        print(f"Added {len(added)} job(s) for {args.story}.")
    elif action == "retry":
        store.retry(args.id)
        print(f"Job {args.id} can start at the next tick.")
    elif action == "resolve":
        job = store.get(args.id)
        if job is None or job.kind != "youtube_upload" or job.status != "failed":
            raise ValueError("Only a failed youtube_upload job can be resolved.")
        checkpoint = {k: v for k, v in job.checkpoint.items()
                      if k not in ("upload_uri", "upload_size", "upload_mtime_ns", "youtube_id")}
        known = job.checkpoint.get("youtube_id")
        if args.youtube_id:
            if known and known != args.youtube_id:
                raise ValueError(f"This job already has video {known}.")
            checkpoint["youtube_id"] = args.youtube_id
        elif known:
            raise ValueError(f"This job already has video {known}: use --youtube-id {known}.")
        store.retry(args.id, checkpoint)
        print(f"Job {args.id} will " + (f"finish video {args.youtube_id}." if args.youtube_id
                                        else "start a new upload session."))
    elif action == "migrate":
        from tellio.migrate import migrate, read_tasks
        tasks = read_tasks(args.source)
        if args.dry_run:
            import tempfile
            from tellio.kernel.store import JobStore
            with tempfile.TemporaryDirectory() as tmp, JobStore(Path(tmp) / "dry.sqlite3") as scratch:
                counts = migrate(tasks, scratch)
        else:
            counts = migrate(tasks, store)
        print(f"{len(tasks)} old task(s) -> " + ("would add:" if args.dry_run else "jobs:"))
        for (kind, status), count in sorted(counts.items()):
            print(f"  {kind:18} {status:8} {count}")


def wake_gpu(argv, sleep=None, clock=None):
    """Wake the GPU PC with Wake-on-LAN and wait until it answers SSH."""
    import time
    from tellio.adapters import gpu
    from tellio.adapters.config import load_config
    sleep, clock = sleep or time.sleep, clock or time.time
    p = argparse.ArgumentParser(prog="tellio wake-gpu", description=wake_gpu.__doc__)
    p.add_argument("--no-wait", action="store_true", help="only send the wake signal")
    p.add_argument("--timeout", type=int, default=300, help="seconds to wait for SSH")
    args = p.parse_args(argv)
    if gpu.available(connect_timeout=5):
        return print("GPU PC is already on")
    mac = load_config("gpu.json")["mac"]
    gpu.wake(mac)
    print(f"wake signal sent to {mac}")
    if args.no_wait:
        return
    start = clock()
    while clock() - start < args.timeout:
        sleep(10)
        if gpu.available(connect_timeout=5):
            return print(f"GPU PC is up after {clock() - start:.0f} s")
    sys.exit(f"GPU PC did not answer SSH within {args.timeout} s: check its BIOS wake setting, or press the power button")


def deploy(argv):
    """Bring this checkout up to origin/main once every test passes on it (cron, every 5 minutes)."""
    argparse.ArgumentParser(prog="tellio deploy", description=deploy.__doc__).parse_args(argv)
    from tellio import deploy as deploying
    deploying.main()


def film(argv):
    from tellio.film.cli import main
    return main(argv)


NATIVE = {"wake-gpu": wake_gpu, "deploy": deploy, "film": film}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in NATIVE:
        return NATIVE[argv[0]](argv[1:])
    if argv and argv[0] in COMMANDS:
        # Original subcommand parsers and help remain available.
        sys.argv = [f"tellio {argv[0]}", *argv[1:]]
        runpy.run_module(COMMANDS[argv[0]], run_name="__main__")
        return
    parser = argparse.ArgumentParser(description=__doc__, epilog="Pipeline commands: " + ", ".join([*COMMANDS, *NATIVE]))
    parser.add_argument("--database", type=Path, default=paths.DATABASE, help="the jobs SQLite file")
    commands = parser.add_subparsers(dest="command", required=True)
    dispatch = commands.add_parser("dispatch", help="one tick: start every job that fits now, then exit (cron)")
    dispatch.add_argument("--wait", type=int, default=0, help="seconds to wait for a busy dispatcher lock")
    dispatch.add_argument("--kind", action="append", metavar="KIND[,KIND]",
                          help="start only jobs of these kinds; repeat or comma-separate")
    dispatch.add_argument("--job", action="append", type=int, metavar="ID",
                          help="start only this job (repeat for more), if it can start now")
    dispatch.add_argument("--dry-run", action="store_true",
                          help="print what a tick would start and why each job waits; change nothing")
    run = commands.add_parser("exec", help="run one job (started by dispatch)")
    run.add_argument("id", type=int)
    run.add_argument("--lock-fd", type=int, required=True, help="the inherited job lock")
    jobs = commands.add_parser("jobs", help="list, add and fix jobs")
    actions = jobs.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="every job, with why it waits")
    listing.add_argument("--kind")
    listing.add_argument("--status", choices=["pending", "running", "done", "failed"])
    listing.add_argument("--story")
    status = actions.add_parser("status", help="counts by kind, story and status")
    status.add_argument("--story")
    add = actions.add_parser("add", help="add one job")
    add.add_argument("kind")
    add.add_argument("--payload", required=True, help='JSON, e.g. \'{"film": "Heat"}\'')
    add.add_argument("--depends-on", help="job ids that must be done first, e.g. 12,13")
    add.add_argument("--priority", type=int, default=0, help="higher starts first")
    add.add_argument("--key", help="a unique name; adding the same key again adds nothing")
    plan = actions.add_parser("plan", help="add render and upload jobs for a story's chapter groups")
    plan.add_argument("story")
    plan.add_argument("--chapters", default="", help="chapter range or comma-separated numbers; default all")
    plan.add_argument("--group", type=int, required=True, help="maximum chapters per new video")
    plan.add_argument("--priority", type=int, default=0)
    plan.add_argument("--dry-run", action="store_true")
    retry = actions.add_parser("retry", help="make a failed or waiting job start at the next tick")
    retry.add_argument("id", type=int)
    resolve = actions.add_parser("resolve", help="after checking YouTube, settle a failed upload")
    resolve.add_argument("id", type=int)
    resolution = resolve.add_mutually_exclusive_group(required=True)
    resolution.add_argument("--youtube-id", help="the video exists: finish its metadata")
    resolution.add_argument("--retry-upload", action="store_true", help="no video exists: upload again")
    migrate = actions.add_parser("migrate", help="copy the old task queue into jobs (one-off)")
    migrate.add_argument("--source", type=Path, default=paths.STATE / "tasks.sqlite3")
    migrate.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    from tellio.kernel.store import JobStore
    try:
        with JobStore(args.database) as store:
            if args.command == "dispatch":
                _dispatch(store, wait=args.wait, only=args.kind, dry_run=args.dry_run, jobs=args.job)
            elif args.command == "exec":
                _exec(store, args)
            else:
                _jobs(store, args)
    except ValueError as error:
        parser.error(str(error))
