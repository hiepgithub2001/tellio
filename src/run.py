#!/usr/bin/env python3
"""Run the pipeline: clean -> split -> voice -> join -> package

Usage:
  python src/run.py <slug> [--chapters 1-2] [--from clean] [--to package] [--voice "Thanh Bình"] [--video]

Each step can also be run alone (src/clean.py, src/split.py, …).
"""

import time

import clean
import join
import split
from common import chapter_parser, parse_chapters

STEPS = ["clean", "split", "voice", "join", "package"]


def main():
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--from", dest="start", choices=STEPS, default="clean")
    p.add_argument("--to", dest="stop", choices=STEPS, default="package")
    p.add_argument("--voice", help="preset voice name (default: config/voice.json)")
    p.add_argument("--video", action="store_true", help="also make mp4")
    args = p.parse_args()
    chapters = parse_chapters(args.chapters, args.slug)
    steps = STEPS[STEPS.index(args.start): STEPS.index(args.stop) + 1]
    print(f"Chapters {chapters[0]}–{chapters[-1]} ({len(chapters)}), steps: {' → '.join(steps)}")

    for step in steps:
        t = time.time()
        print(f"\n== {step} ==")
        if step == "clean":
            clean.run(args.slug, chapters)
        elif step == "split":
            split.run(args.slug, chapters)
        elif step == "voice":
            import voice  # loads VieNeu only when needed
            voice.run(args.slug, chapters, args.voice)
        elif step == "join":
            join.run(args.slug, chapters)
        elif step == "package":
            import package
            package.run(args.slug, chapters, args.video)
        print(f"   ({time.time() - t:.0f} s)")


if __name__ == "__main__":
    main()
