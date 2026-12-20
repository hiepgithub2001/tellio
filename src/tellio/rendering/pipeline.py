#!/usr/bin/env python3
"""Run the pipeline: clean -> split -> voice -> join -> package

Usage:
  python src/run.py <slug> [--chapters 1-2] [--from clean] [--to package] [--voice basic] [--video | --video-only] [--keep-wav]

clean and split run for all chapters first. voice, join and package then run one
chapter at a time, and package deletes that chapter's wavs, so wav files never
pile up on disk (use --keep-wav to keep them).

Each step can also be run alone (src/clean.py, src/split.py, …).
"""

import time

from tellio.text import clean
from tellio.rendering import join
from tellio.text import split
from tellio.core.arguments import chapter_parser
from tellio.adapters.storage import parse_chapters

STEPS = ["clean", "split", "voice", "join", "package"]


def main():
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--from", dest="start", choices=STEPS, default="clean")
    p.add_argument("--to", dest="stop", choices=STEPS, default="package")
    p.add_argument("--voice", help="preset voice name (default: config/voice.json)")
    p.add_argument("--video", action="store_true", help="also make mp4")
    p.add_argument("--video-only", action="store_true", help="make mp4 (and srt) instead of mp3")
    p.add_argument("--keep-wav", action="store_true", help="keep segments/ and the chapter wav")
    args = p.parse_args()
    chapters = parse_chapters(args.chapters, args.slug)
    steps = STEPS[STEPS.index(args.start): STEPS.index(args.stop) + 1]
    print(f"Chapters {chapters[0]}–{chapters[-1]} ({len(chapters)}), steps: {' → '.join(steps)}")

    for step in [s for s in steps if s in ("clean", "split")]:
        t = time.time()
        print(f"\n== {step} ==")
        (clean if step == "clean" else split).run(args.slug, chapters)
        print(f"   ({time.time() - t:.0f} s)")

    audio = [s for s in steps if s in ("voice", "join", "package")]
    tts = None
    for n in chapters if audio else []:
        t = time.time()
        print(f"\n== chapter {n}: {' → '.join(audio)} ==")
        if "voice" in audio:
            from tellio.rendering import voice  # loads VieNeu only when needed, once for all chapters
            tts = voice.run(args.slug, [n], args.voice, tts)
        if "join" in audio:
            join.run(args.slug, [n])
        if "package" in audio:
            from tellio.rendering import package
            package.run(args.slug, [n], args.video, args.video_only, args.keep_wav)
        print(f"   ({time.time() - t:.0f} s)")


if __name__ == "__main__":
    main()
