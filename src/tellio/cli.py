"""Unified command line for the pipeline and NAS task queue."""

import argparse
import runpy
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from tellio.jobs.repository import DEFAULT_DATABASE, Repository


COMMANDS = {
    "fetch-truyenfull": "tellio.ingestion.truyenfull",
    "fetch-vietnamthuquan": "tellio.ingestion.vietnamthuquan",
    "fetch-youtube-video": "tellio.ingestion.youtube_video",
    "fetch-youtube-playlist": "tellio.ingestion.youtube_playlist",
    "import-pdf": "tellio.ingestion.pdf",
    "transcribe": "tellio.ingestion.whisper",
    "clean": "tellio.text.clean",
    "split": "tellio.text.split",
    "voice": "tellio.rendering.voice",
    "join": "tellio.rendering.join",
    "package": "tellio.rendering.package",
    "render": "tellio.rendering.pipeline",
    "upload": "tellio.publishing.uploader",
    "publish": "tellio.publishing.pipeline",
    "join-book": "tellio.media.join_book",
    "dub": "tellio.dubbing.pipeline",
    "wake-gpu": "tellio.infrastructure.wake_gpu",
}


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if timestamp is not None else "-"


def _queue(args):
    from tellio.core.storage import parse_chapters
    from tellio.jobs.planning import plan_story

    with Repository(args.database) as repo:
        if args.action == "enqueue":
            numbers = parse_chapters(args.chapters, args.story) if args.chapters else None
            groups = plan_story(args.story, args.group, numbers, args.priority, repo.tasks(args.story))
            counts = Counter(group.status for group in groups)
            for status, count in sorted(counts.items()):
                print(f"{status}: {count}")
            if args.dry_run:
                print(f"Would enqueue {len(groups)} video(s) ({sum(len(g.chapters) for g in groups)} chapters).")
                return
            added = repo.enqueue(groups)
            print(f"Enqueued {added} video(s) for {args.story}.")
        elif args.action == "list":
            for task in repo.tasks(args.story):
                if args.status and task.status != args.status:
                    continue
                print(f"{task.id:5} {task.status:20} {task.label:48} "
                      f"failures={task.retry_count} retry={_utc(task.next_retry_at)} video={task.youtube_id or '-'}")
                if task.last_error:
                    print(f"      {task.last_error}")
        elif args.action == "status":
            tasks = repo.tasks(args.story)
            counts = Counter((task.story, task.status) for task in tasks)
            chapters = Counter()
            for task in tasks:
                chapters[task.story, task.status] += len(task.chapters)
            for (story, status), count in sorted(counts.items()):
                print(f"{story:36} {status:20} {count:5} videos  {chapters[story, status]:5} chapters")
        elif args.action == "retry":
            repo.retry(args.id)
            print(f"Task {args.id} is now eligible for retry.")
        elif args.action == "resolve":
            repo.resolve(args.id, args.youtube_id)
            if args.youtube_id:
                print(f"Task {args.id} will resume metadata for {args.youtube_id}.")
            else:
                print(f"Task {args.id} will start a new upload session.")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in COMMANDS:
        # Original subcommand parsers and help remain available.
        sys.argv = [f"tellio {argv[0]}", *argv[1:]]
        runpy.run_module(COMMANDS[argv[0]], run_name="__main__")
        return
    parser = argparse.ArgumentParser(description=__doc__, epilog="Pipeline commands: " + ", ".join(COMMANDS))
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE, help="local SQLite database path")
    commands = parser.add_subparsers(dest="command", required=True)
    queue = commands.add_parser("queue", help="inspect or manage video tasks")
    actions = queue.add_subparsers(dest="action", required=True)
    enqueue = actions.add_parser("enqueue", help="plan groups from an existing story")
    enqueue.add_argument("story")
    enqueue.add_argument("--chapters", default="", help="chapter range or comma-separated numbers; default all")
    enqueue.add_argument("--group", type=int, required=True, help="maximum chapters per new video")
    enqueue.add_argument("--priority", type=int, default=0, help="higher numbers are processed first")
    enqueue.add_argument("--dry-run", action="store_true")
    listing = actions.add_parser("list", help="list individual tasks")
    listing.add_argument("--story")
    listing.add_argument("--status")
    status = actions.add_parser("status", help="summarize task states")
    status.add_argument("--story")
    retry = actions.add_parser("retry", help="make a failed task eligible")
    retry.add_argument("id", type=int)
    resolve = actions.add_parser("resolve", help="resolve an uncertain upload after checking YouTube")
    resolve.add_argument("id", type=int)
    resolution = resolve.add_mutually_exclusive_group(required=True)
    resolution.add_argument("--youtube-id", help="attach the confirmed existing video")
    resolution.add_argument("--retry-upload", action="store_true", help="confirm that no video was uploaded")
    worker = commands.add_parser("worker", help="consume one task")
    worker.add_argument("kind", choices=["render", "upload"])
    worker.add_argument("--once", action="store_true", help="process at most one video (the default)")
    args = parser.parse_args(argv)
    try:
        if args.command == "queue":
            _queue(args)
        elif args.kind == "render":
            from tellio.jobs.render_worker import run_once
            print(f"{datetime.now(timezone.utc).isoformat()} render worker", flush=True)
            run_once(args.database)
        else:
            from tellio.jobs.upload_worker import run_once
            print(f"{datetime.now(timezone.utc).isoformat()} upload worker", flush=True)
            run_once(args.database)
    except ValueError as error:
        parser.error(str(error))
