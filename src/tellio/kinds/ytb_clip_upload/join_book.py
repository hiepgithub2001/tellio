"""Join every chapter of a story into one video, for a whole-book upload or for Jellyfin.

  tellio join-book <slug>

Writes, in stories/<slug>/:
  <slug>.mp4            all chapter mp4s end to end (no re-encoding)
  <slug>.srt            the chapter subtitles, each shifted to its place in the long video
  <slug>-chapters.txt   one "time title" line per chapter (YouTube turns these into chapter markers)
Every chapter needs its mp4 first (tellio render ... --video-only).
"""
import shutil
import sys

from tellio.adapters.storage import load_json, story_dir
from tellio.shared.video import build_group, clock, mp4_path, mp4_seconds


def main():
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    slug = sys.argv[1]
    book = load_json(story_dir(slug) / "book.json")
    chs = [dict(c) for c in book["chapters"]]
    for c in chs:
        c.pop("youtube_id", None)  # build_group skips the join for chapters already on YouTube
    missing = [c["n"] for c in chs if not mp4_path(slug, c["n"]).exists()]
    if missing:
        sys.exit(f"no mp4 for chapter(s) {missing[:10]}: run  tellio render {slug} --video-only  first")
    starts, t = [], 0.0
    for c in chs:
        starts.append(t)
        t += mp4_seconds(mp4_path(slug, c["n"]))
    mp4, srt = build_group(slug, chs, starts)
    out = story_dir(slug)
    shutil.move(mp4, out / f"{slug}.mp4")
    shutil.move(srt, out / f"{slug}.srt")
    (out / f"{slug}-chapters.txt").write_text(
        "".join(f"{clock(s)} {c['title']}\n" for c, s in zip(chs, starts)), encoding="utf-8")
    shutil.rmtree(out / "groups", ignore_errors=True)
    got = mp4_seconds(out / f"{slug}.mp4")
    print(f"joined {len(chs)} chapters: {clock(got)} (parts sum {clock(t)}, diff {got - t:.2f} s)")


if __name__ == "__main__":
    main()
