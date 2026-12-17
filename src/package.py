#!/usr/bin/env python3
"""Packager: out/chuong-NNNN.wav -> .mp3, .srt and (with --video) .mp4

  mp3: loudness evened to -16 LUFS (the usual level for spoken audio online)
  srt: subtitles from block timings; long blocks are cut at sentence ends and
       commas, with time shared out by length (close, not word-exact)
  mp4: a still picture plus the audio, for YouTube and TikTok. The picture is
       stories/<slug>/cover.jpg: one picture per story, also every video's YouTube
       thumbnail. Built once from cover-source.* or the book title (see find_cover).

ffmpeg comes bundled with the imageio-ffmpeg package, on Linux and Windows.

Usage:  python src/package.py <slug> [--chapters 1-2] [--video | --video-only]
        --video-only: mp4 and srt, no mp3 (audio evened the same way)
"""

import re
import shutil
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


FONT_DIR = "/usr/share/fonts/truetype/dejavu/"


def wrap(draw, text, font, width):
    lines, line = [], ""
    for word in text.split():
        test = f"{line} {word}".strip()
        if draw.textlength(test, font=font) <= width or not line:
            line = test
        else:
            lines.append(line)
            line = word
    return lines + [line] if line else lines


def make_cover(book_title, source, path):
    """One 1280x720 picture per story. With a cover-source image: the cover on the
    right over a blurred, darkened copy of itself, the book title on the left.
    Without one: the title on a dark background. DejaVu fonts cover Vietnamese."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
    W, H = 1280, 720
    text_width = 1088
    if source:
        art = Image.open(source).convert("RGB")
        scale = max(W / art.width, H / art.height)
        back = art.resize((round(art.width * scale), round(art.height * scale)))
        back = back.crop(((back.width - W) // 2, (back.height - H) // 2, (back.width + W) // 2, (back.height + H) // 2))
        img = ImageEnhance.Brightness(back.filter(ImageFilter.GaussianBlur(28))).enhance(0.35)
        h = H - 80
        front = art.resize((round(art.width * h / art.height), h))
        img.paste(front, (W - front.width - 40, 40))
        text_width = W - front.width - 40 - 96 - 48
    else:
        img = Image.new("RGB", (W, H), "#14161a")
    d = ImageDraw.Draw(img)
    small = ImageFont.truetype(FONT_DIR + "DejaVuSans.ttf", 34)
    size = 120
    big = ImageFont.truetype(FONT_DIR + "DejaVuSerif-Bold.ttf", size)
    while size > 48 and (max(d.textlength(w, font=big) for w in book_title.split()) > text_width
                         or len(wrap(d, book_title, big, text_width)) * size * 1.15 > H - 350):
        size -= 8
        big = ImageFont.truetype(FONT_DIR + "DejaVuSerif-Bold.ttf", size)
    d.rectangle([96, 220, 176, 228], fill="#f2a93b")
    d.text((96, 250), "TRUYỆN AUDIO", font=small, fill="#c9d1cc")
    y = 310
    for line in wrap(d, book_title, big, text_width)[:3]:
        d.text((96, y), line, font=big, fill="#f4f6f5")
        y += round(size * 1.15)
    img.save(path, "JPEG", quality=90)
    return path


def part(path):
    """chuong-0001.mp4 -> chuong-0001.part.mp4: written first, renamed when complete."""
    return path.with_name(path.stem + ".part" + path.suffix)


def find_cover(slug, build=True):
    """The story's one picture: cover.jpg (or .png), used in every mp4 and as every
    YouTube thumbnail. Built once from cover-source.* (the fetcher saves the site's
    cover there) or from the book title. Delete cover.jpg to build it again."""
    folder = story_dir(slug)
    for name in ("cover.jpg", "cover.png"):
        if (folder / name).exists():
            return folder / name
    if not build:
        return None
    source = next(iter(sorted(folder.glob("cover-source.*"))), None)
    title = load_json(folder / "book.json")["title"]
    return make_cover(title, source, folder / "cover.jpg")


def run(slug, chapters, video=False, video_only=False, keep_wav=False):
    for n in chapters:
        folder = chapter_dir(slug, n)
        script = load_json(folder / "script.json")
        if "start" not in script["blocks"][-1]:
            raise SystemExit(f"[{n:04d}] no timings: run join.py first")
        out = folder / "out"
        wav, mp3 = out / f"chuong-{n:04d}.wav", out / f"chuong-{n:04d}.mp3"

        loudnorm = ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ac", "1", "-ar", "44100"]
        (out / f"chuong-{n:04d}.srt").write_text(make_srt(script["blocks"]), encoding="utf-8")
        made = ["srt"]
        if video_only:
            mp3.unlink(missing_ok=True)  # an old mp3 would no longer match the video
        else:
            ffmpeg("-i", str(wav), *loudnorm, "-c:a", "libmp3lame", "-b:a", "128k", str(part(mp3)))
            part(mp3).replace(mp3)
            made.insert(0, "mp3")

        if video or video_only:
            cover = find_cover(slug)
            picture = ["-framerate", "1", "-loop", "1", "-i", str(cover)]
            sound = ["-i", str(wav), *loudnorm] if video_only else ["-i", str(mp3)]
            ffmpeg(*picture, *sound,
                   "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
                          "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                   "-r", "1", "-c:v", "libx264", "-tune", "stillimage",
                   "-c:a", "aac", "-b:a", "160k",
                   "-t", f"{script['duration']:.3f}",  # The cover input loops, so cut it at the chapter duration.
                   str(part(out / f"chuong-{n:04d}.mp4")))
            # renamed only when complete: an mp4 that exists is whole, so the uploader can trust it
            part(out / f"chuong-{n:04d}.mp4").replace(out / f"chuong-{n:04d}.mp4")
            made.append("mp4")

        if not keep_wav:  # wavs are big (~140 MB a chapter) and only needed to make the files above
            wav.unlink(missing_ok=True)
            shutil.rmtree(folder / "segments", ignore_errors=True)
        set_status(slug, n, "packaged")
        print(f"  [{n:04d}] {', '.join(made)} in {out}" + ("" if keep_wav else "; wavs deleted"))


if __name__ == "__main__":
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--video", action="store_true", help="also make an mp4 with a still picture")
    p.add_argument("--video-only", action="store_true", help="mp4 and srt only, no mp3")
    p.add_argument("--keep-wav", action="store_true", help="keep segments/ and the chapter wav")
    args = p.parse_args()
    run(args.slug, parse_chapters(args.chapters, args.slug), args.video, args.video_only, args.keep_wav)
