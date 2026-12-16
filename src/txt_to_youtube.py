#!/usr/bin/env python3
"""Story text -> one YouTube video, in one command.

  1. Every chapter in the range without an mp4 is cleaned, split, voiced, joined and
     packaged (run.py --video-only). This runs on the GPU PC over ssh when
     config/gpu.json names one, otherwise on this machine.
  2. The chapters are uploaded as ONE video: subtitles, chapter markers, thumbnail,
     playlist (upload.py). With --group N, one video per N chapters, and each group
     is uploaded as soon as it is made, before the next group is rendered. If YouTube
     refuses (daily quota), the remaining groups are still rendered.

Chapters must be fetched first (truyen_full_live_fetcher.py, ytb_video_fetcher.py or ytb_playlist_fetcher.py). Every step skips finished work,
so after a crash, a dropped connection or a full quota just run it again.

Usage:
  python src/txt_to_youtube.py --chapters 21-40 --dry-run   # what would be made and uploaded
  python src/txt_to_youtube.py --chapters 21-40             # make + upload: one video
  python src/txt_to_youtube.py --chapters 21-100 --group 20 # 4 videos of 20 chapters
  python src/txt_to_youtube.py --chapters 1-1730 --render-only   # only make the mp4s, upload later
  python src/txt_to_youtube.py quan-khi --chapters 21-40 [--privacy unlisted]
  (the story name can be left out while stories/ holds only one story)
"""

import argparse
import subprocess
import sys
from pathlib import Path

import upload
from common import ROOT, load_config, parse_chapters

SRC = Path(__file__).resolve().parent


def only_story():
    stories = sorted(p.parent.name for p in (ROOT / "stories").glob("*/book.json"))
    if len(stories) != 1:
        raise SystemExit(f"Name the story: one of {', '.join(stories) or '(none fetched yet)'}")
    return stories[0]


def spec(numbers):
    """[21, 22, 23, 25] -> '21-23,25'"""
    parts, start = [], None
    for i, n in enumerate(numbers):
        start = n if start is None else start
        if i + 1 == len(numbers) or numbers[i + 1] != n + 1:
            parts.append(f"{start}-{n}" if n != start else str(n))
            start = None
    return ",".join(parts)


def render(slug, chapters):
    gpu = load_config("gpu.json")
    args = f"run.py {slug} --chapters {spec(chapters)} --video-only"
    if gpu.get("ssh"):
        print(f"Making {len(chapters)} chapter(s) on {gpu['ssh']} (about 40 s each)", flush=True)
        # keepalive: if the GPU PC switches off or sleeps, ssh gives up after ~1 min instead of hanging
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=4", gpu["ssh"], f"cd {gpu['root']}/src && {gpu['python']} {args}"]
    else:
        print(f"Making {len(chapters)} chapter(s) on this machine", flush=True)
        cmd = [sys.executable, *args.split()]
    if subprocess.run(cmd, cwd=SRC).returncode != 0:
        done = [n for n in chapters if upload.mp4_path(slug, n).exists()]
        raise SystemExit(f"\nRendering stopped ({len(done)} of {len(chapters)} chapters made). Nothing was "
                         f"uploaded. If the GPU PC was switched off, start it (and WSL), then run the same "
                         f"command again: finished chapters and finished blocks are kept.")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("slug", nargs="?", help="story folder name (default: the only story)")
    p.add_argument("--chapters", required=True, help="e.g. 21-40: these chapters become one video")
    p.add_argument("--privacy", choices=["private", "unlisted", "public"], help="default: config/youtube.json")
    p.add_argument("--dry-run", action="store_true", help="show what would be made and uploaded, change nothing")
    p.add_argument("--group", type=int, metavar="N", help="N chapters per video (default: the whole range is one video)")
    p.add_argument("--render-only", action="store_true", help="make the missing mp4s, upload nothing")
    args = p.parse_args()
    slug = args.slug or only_story()
    chapters = parse_chapters(args.chapters, slug)

    todo = [n for n in chapters if not upload.mp4_path(slug, n).exists()]
    if args.dry_run:
        if not todo and args.render_only:
            print(f"All {len(chapters)} chapter(s) already have an mp4.")
            return
        if not todo:
            upload.run(slug, chapters, args.privacy, dry_run=True, group=args.group)
            return
        gpu = load_config("gpu.json").get("ssh") or "this machine"
        book = upload.load_json(upload.story_dir(slug) / "book.json")
        first = next(c for c in book["chapters"] if c["n"] == chapters[0])
        cfg = load_config("youtube.json")
        title = upload.metadata(book, first, cfg, "")["snippet"]["title"] if len(chapters) == 1 else \
            cfg["group_title"].format(book=book["title"], first=chapters[0], last=chapters[-1],
                                      book_tag=book["title"].replace(" ", ""), chapters="")
        print(f"1. Make chapter(s) {spec(todo)} on {gpu}: about {len(todo) * 40 // 60 + 1} min")
        if args.render_only:
            print("Nothing was made. Run without --dry-run to do it.")
            return
        size = args.group or len(chapters)
        videos = [chapters[i:i + size] for i in range(0, len(chapters), size)]
        if len(videos) == 1:
            print(f"2. Upload chapters {spec(chapters)} as one video: {title!r}, "
                  f"about {len(chapters) * 8.5 / 60:.1f} h, 2,050 of the 10,000 daily API units")
        else:
            print(f"2. Upload {len(videos)} videos: " + ", ".join(spec(v) for v in videos)
                  + f"; {len(videos) * 2050:,} of the 10,000 daily API units")
        print("Nothing was made or sent. Run without --dry-run to do it; after step 1, "
              "--dry-run shows the full description with chapter markers.")
        return
    if args.render_only:
        if todo:
            render(slug, todo)
        print(f"\nAll {len(chapters)} chapter(s) have an mp4. Upload later with --chapters/--group.")
        return
    if (args.group or len(chapters)) > 1 and not upload.long_uploads_allowed(upload.login()):
        raise SystemExit("Several chapters make a video over 15 min, which YouTube allows only on a "
                         "phone-verified channel: verify it at youtube.com/verify first.")
    size = args.group or len(chapters)
    stopped = None  # why uploads stopped (e.g. the daily quota); rendering goes on regardless
    for i in range(0, len(chapters), size):
        video = chapters[i:i + size]
        if todo := [n for n in video if not upload.mp4_path(slug, n).exists()]:
            render(slug, todo)
        if missing := [n for n in video if not upload.mp4_path(slug, n).exists()]:
            raise SystemExit(f"No mp4 for chapter(s) {spec(missing)}: see the output above")
        if stopped:
            continue
        print(f"\n== upload chapters {spec(video)} ==", flush=True)
        try:  # each group goes up as soon as it is made
            upload.run(slug, video, args.privacy)
        except SystemExit as e:
            stopped = str(e)
            print(f"Uploads stopped: {stopped}\nRendering the remaining chapters anyway.", flush=True)
    if stopped:
        raise SystemExit(f"\nAll chapters are made; uploads stopped early: {stopped}")


if __name__ == "__main__":
    main()
