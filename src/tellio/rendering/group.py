"""Render missing chapters in one job, releasing the TTS model before video encoding."""

import subprocess
import sys

from tellio.core.arguments import chapter_parser
from tellio.core.config import ROOT
from tellio.adapters.storage import chapter_dir, load_json, parse_chapters
from tellio.media.video import mp4_path, srt_path
from tellio.media.subtitles import make_srt


def render(story, chapters):
    for n in chapters:
        video = mp4_path(story, n)
        subtitle = srt_path(story, n)
        script_path = chapter_dir(story, n) / "script.json"
        if video.is_file() and video.stat().st_size:
            if subtitle.is_file() and subtitle.stat().st_size:
                continue
            if script_path.is_file():
                blocks = load_json(script_path)["blocks"]
                if blocks and all("start" in block and "end" in block for block in blocks):
                    temporary = subtitle.with_suffix(".srt.tmp")
                    temporary.write_text(make_srt(blocks), encoding="utf-8")
                    temporary.replace(subtitle)
                    continue
        print(f"[{n}] rendering {story}", flush=True)
        raw = chapter_dir(story, n) / "raw.txt"
        start = "clean" if raw.is_file() else "voice"
        base = [sys.executable, "-u", "-m", "tellio.rendering.pipeline", story,
                "--chapters", str(n), "--video-only"]
        for steps in (["--from", start, "--to", "voice"], ["--from", "join"]):
            subprocess.run([*base, *steps], cwd=ROOT / "src", check=True)


def main():
    args = chapter_parser(__doc__).parse_args()
    render(args.slug, parse_chapters(args.chapters, args.slug))


if __name__ == "__main__":
    main()
