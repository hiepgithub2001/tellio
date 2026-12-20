"""Chapter video paths, durations, and lossless group merging."""

import re
import subprocess

from tellio.adapters.storage import chapter_dir, story_dir
from tellio.adapters.ffmpeg import FFMPEG, ffmpeg, part
from tellio.media.subtitles import shift_srt


def clock(seconds):
    t = int(seconds)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def mp4_path(slug, n):
    return chapter_dir(slug, n) / "out" / f"chuong-{n:04d}.mp4"


def srt_path(slug, n):
    return mp4_path(slug, n).with_suffix(".srt")


def ready(slug, numbers):
    """Every chapter has a non-empty video and subtitle."""
    return all(path.is_file() and path.stat().st_size > 0
               for n in numbers for path in (mp4_path(slug, n), srt_path(slug, n)))


def mp4_seconds(path):
    info = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True).stderr
    h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info).groups()
    return int(h) * 3600 + int(m) * 60 + float(sec)


def build_group(slug, chs, starts, reuse_video=False):
    """Join the chapters' mp4s (stream copy: seconds, no quality loss) and their srts."""
    folder = story_dir(slug) / "groups"
    folder.mkdir(exist_ok=True)
    name = f"chuong-{chs[0]['n']:04d}-{chs[-1]['n']:04d}"
    mp4, srt, listing = folder / f"{name}.mp4", folder / f"{name}.srt", folder / f"{name}.txt"
    cues = []
    for ch, t in zip(chs, starts):
        subtitle = srt_path(slug, ch["n"])
        if subtitle.exists():
            cues += shift_srt(subtitle.read_text(encoding="utf-8"), t, len(cues) + 1)
    srt.write_text("\n\n".join(cues) + "\n", encoding="utf-8")
    if not chs[0].get("youtube_id") and not reuse_video:
        listing.write_text("".join(f"file '{mp4_path(slug, ch['n'])}'\n" for ch in chs), encoding="utf-8")
        try:
            ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(part(mp4)))
            part(mp4).replace(mp4)
        finally:
            listing.unlink(missing_ok=True)
            part(mp4).unlink(missing_ok=True)
    return mp4, srt
