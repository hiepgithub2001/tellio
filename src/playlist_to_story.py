#!/usr/bin/env python3
"""YouTube playlist of a book reading -> a Tellio story: one chapter per video.

Downloads every video's Vietnamese subtitles (made by the channel, or YouTube's
automatic ones) into stories/<slug>/subtitles/, the first video's thumbnail as
the cover, then writes each chapter's raw.txt, clean.txt and script.json, ready
for run.py. A rerun downloads only what is missing.

Chapter titles are the video titles without the parts every video shares
(" - Truyện Audio", "| Sách Nói Hay", the book's name). If a video plays the
same reading several times over, one copy is kept.

Usage:
  python src/playlist_to_story.py "https://www.youtube.com/playlist?list=..." [--slug x] [--title "..."]
  python src/playlist_to_story.py URL --reverse      # the playlist lists the last part first
  python src/playlist_to_story.py URL --dry-run      # show the chapters, download nothing
"""

import argparse
import re
import unicodedata
import urllib.request
from urllib.parse import parse_qs, urlparse

import yt_dlp

import clean
import split
from common import story_dir
from vtt_to_story import subtitle_text, without_loops, write_story

SEPARATORS = re.compile(r"\s*(?:\||｜|\s-\s|\s–\s)\s*")


def slugify(text):
    text = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def playlist(url):
    """(title, [(video id, video title)]). A link to one video of the playlist works too."""
    list_id = parse_qs(urlparse(url).query).get("list")
    if list_id:
        url = f"https://www.youtube.com/playlist?list={list_id[0]}"
    with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    return info.get("title") or "", [(e["id"], e.get("title") or e["id"]) for e in info["entries"] if e]


def book_title(playlist_title):
    return SEPARATORS.split(playlist_title)[0].strip() or playlist_title


def chapter_titles(titles, book):
    """Drop the title parts that more than half the videos share, then the book's name in front."""
    pieces = [[p.strip(" []") for p in SEPARATORS.split(t) if p.strip(" []")] for t in titles]
    shared = lambda p: sum(p in qs for qs in pieces)  # noqa: E731
    common = {p for ps in pieces for p in set(ps) if shared(p) >= 2 and shared(p) * 2 > len(pieces)}
    out = []
    for t, ps in zip(titles, pieces):
        name = " - ".join(p for p in ps if p not in common) or t
        if book and name.lower().startswith(book.lower()) and len(name) > len(book):
            name = name[len(book):].strip(" :-–|")
        out.append(name[:1].upper() + name[1:])
    return out


def download_subtitles(video_id, folder, n):
    """folder/NN-<id>.vi.vtt; None when the video has no Vietnamese subtitles."""
    done = list(folder.glob(f"{n:02d}-{video_id}.vi.*"))
    if done:
        return done[0]
    opts = {"skip_download": True, "writesubtitles": True, "writeautomaticsub": True,
            "subtitleslangs": ["vi"], "subtitlesformat": "vtt", "quiet": True, "no_warnings": True, "noprogress": True,
            "outtmpl": str(folder / f"{n:02d}-{video_id}.%(ext)s")}
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    found = list(folder.glob(f"{n:02d}-{video_id}.vi.*"))
    return found[0] if found else None


def save_cover(video_id, folder):
    """The first video's thumbnail. Full-size (1280x720) is used as it is; a smaller one
    becomes cover-source.jpg, which package.py frames into a 1280x720 cover."""
    if (folder / "cover.jpg").exists() or (folder / "cover-source.jpg").exists():
        return
    for name, target in (("maxresdefault", "cover.jpg"), ("hqdefault", "cover-source.jpg")):
        try:
            data = urllib.request.urlopen(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg", timeout=20).read()
        except Exception:
            continue
        (folder / target).write_bytes(data)
        if target == "cover.jpg":
            (folder / "cover-source.jpg").write_bytes(data)
        return


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("url", help="the playlist's link")
    p.add_argument("--slug", help="folder name under stories/ (default: from the book title)")
    p.add_argument("--title", help="book title (default: the playlist title before its first ' - ' or '|')")
    p.add_argument("--reverse", action="store_true", help="the playlist lists the last part first")
    p.add_argument("--dry-run", action="store_true", help="show the plan, download nothing")
    args = p.parse_args()

    ptitle, videos = playlist(args.url)
    if args.reverse:
        videos.reverse()
    title = args.title or book_title(ptitle)
    slug = args.slug or slugify(title)
    names = chapter_titles([t for _, t in videos], title)
    print(f"{title}  ->  stories/{slug}/  ({len(videos)} videos, one chapter each)")
    for n, ((vid, _), name) in enumerate(zip(videos, names), 1):
        print(f"  [{n:04d}] {vid}  {name}")
    if args.dry_run:
        return

    folder = story_dir(slug)
    subs = folder / "subtitles"
    subs.mkdir(parents=True, exist_ok=True)
    save_cover(videos[0][0], folder)
    chapters, missing = [], []
    for n, ((vid, _), name) in enumerate(zip(videos, names), 1):
        f = download_subtitles(vid, subs, n)
        if not f:
            missing.append(f"{n} ({vid})")
            continue
        text = without_loops(subtitle_text(f))
        print(f"  [{n:04d}] subtitles: {len(text.split()):>6} words")
        chapters.append((name, text))
    (subs / "README.txt").write_text(
        f"{ptitle}\n{args.url}\n" + "".join(f"{n:02d}  {name}  https://www.youtube.com/watch?v={vid}\n"
                                           for n, ((vid, _), name) in enumerate(zip(videos, names), 1)),
        encoding="utf-8")
    if missing:
        raise SystemExit(f"No Vietnamese subtitles for video(s) {', '.join(missing)}: nothing written. "
                         "Remove them from the playlist (or wait for YouTube's automatic ones), then rerun.")

    write_story(slug, title, chapters, f"playlist {args.url}")
    numbers = list(range(1, len(chapters) + 1))
    clean.run(slug, numbers)
    split.run(slug, numbers)
    print(f"next: python src/run.py {slug} --chapters 1-{len(chapters)} --video-only   (on the GPU PC)")


if __name__ == "__main__":
    main()
