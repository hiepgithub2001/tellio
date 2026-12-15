#!/usr/bin/env python3
"""Packager: out/chuong-NNNN.wav -> .mp3, .srt and (with --video) .mp4

  mp3: loudness evened to -16 LUFS (the usual level for spoken audio online)
  srt: subtitles from block timings; long blocks are cut at sentence ends and
       commas, with time shared out by length (close, not word-exact)
  mp4: a still picture plus the audio, for YouTube and TikTok. The picture is
       stories/<slug>/cover.jpg (or .png) if present, otherwise a dark screen.

ffmpeg comes bundled with the imageio-ffmpeg package, on Linux and Windows.

Usage:  python src/package.py <slug> [--chapters 1-2] [--video]
"""

import re
import subprocess

import imageio_ffmpeg

from common import chapter_dir, chapter_parser, load_json, parse_chapters, set_status, story_dir

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
MAX_LINE = 84  # about two subtitle lines


def ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def pieces(text):
    """Cut a block into subtitle-sized pieces: sentence ends first, then commas."""
    out = []
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        while len(sentence) > MAX_LINE:
            cut = sentence.rfind(", ", 0, MAX_LINE)
            cut = cut + 1 if cut > 20 else sentence.rfind(" ", 0, MAX_LINE)
            if cut <= 0:
                break
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            out.append(sentence)
    return out


def stamp(seconds):
    ms = int(round(seconds * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def make_srt(blocks):
    lines, k = [], 0
    for b in blocks:
        parts = pieces(b["text"])
        total = sum(len(p) for p in parts) or 1
        t = b["start"]
        for p in parts:
            end = t + (b["end"] - b["start"]) * len(p) / total
            k += 1
            prefix = "— " if b["type"] == "dialogue" else ""
            lines += [str(k), f"{stamp(t)} --> {stamp(end)}", prefix + p, ""]
            t = end
    return "\n".join(lines)


def find_cover(slug):
    for name in ("cover.jpg", "cover.png"):
        if (story_dir(slug) / name).exists():
            return story_dir(slug) / name
    return None


def run(slug, chapters, video=False):
    for n in chapters:
        folder = chapter_dir(slug, n)
        script = load_json(folder / "script.json")
        if "start" not in script["blocks"][-1]:
            raise SystemExit(f"[{n:04d}] no timings: run join.py first")
        out = folder / "out"
        wav, mp3 = out / f"chuong-{n:04d}.wav", out / f"chuong-{n:04d}.mp3"

        ffmpeg("-i", str(wav), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ac", "1",
               "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "128k", str(mp3))
        (out / f"chuong-{n:04d}.srt").write_text(make_srt(script["blocks"]), encoding="utf-8")
        made = ["mp3", "srt"]

        if video:
            cover = find_cover(slug)
            picture = (["-loop", "1", "-i", str(cover)] if cover else
                       ["-f", "lavfi", "-i", "color=c=0x14161a:s=1280x720:r=1"])
            ffmpeg(*picture, "-i", str(mp3),
                   "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
                          "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                   "-r", "1", "-c:v", "libx264", "-tune", "stillimage",
                   "-c:a", "aac", "-b:a", "160k", "-shortest", str(out / f"chuong-{n:04d}.mp4"))
            made.append("mp4")

        set_status(slug, n, "packaged")
        print(f"  [{n:04d}] {', '.join(made)} in {out}")


if __name__ == "__main__":
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--video", action="store_true", help="also make an mp4 with a still picture")
    args = p.parse_args()
    run(args.slug, parse_chapters(args.chapters, args.slug), args.video)
