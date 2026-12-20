#!/usr/bin/env python3
"""Joiner: segments/*.wav + pauses -> out/chuong-NNNN.wav

For each block: trim the silence VieNeu left at its start and end, then add the
block's pause_after (varied by ±jitter, with a fixed seed per chapter so a rerun
gives the same result). Writes each block's start and end time into
script.json, which the packager uses for subtitles.

Usage:  tellio join <slug> [--chapters 1-2]
"""

import random

import numpy as np
import soundfile as sf

from tellio.adapters.storage import chapter_dir, load_json, parse_chapters, save_json, set_status

from tellio.shared.arguments import chapter_parser

from tellio.adapters.config import load_config

SILENCE = 10 ** (-45 / 20)   # quieter than -45 dBFS counts as silence
KEEP = 0.03                  # keep 30 ms around speech so words are not clipped


def trim(audio, sr):
    loud = np.flatnonzero(np.abs(audio) > SILENCE)
    if loud.size == 0:
        return audio[:0]
    keep = int(KEEP * sr)
    return audio[max(0, loud[0] - keep): loud[-1] + keep + 1]


def run(slug, chapters):
    jitter = load_config("pauses.json")["jitter"]
    for n in chapters:
        folder = chapter_dir(slug, n)
        script_path = folder / "script.json"
        script = load_json(script_path)
        missing = [b["id"] for b in script["blocks"] if not (folder / b.get("wav", "-")).exists()]
        if missing:
            raise SystemExit(f"[{n:04d}] blocks without audio: {missing[:10]}… run tellio voice first")

        rng = random.Random(n)
        pieces, t, sr = [], 0.0, None
        for b in script["blocks"]:
            audio, rate = sf.read(str(folder / b["wav"]), dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
            sr = sr or rate
            if rate != sr:
                raise SystemExit(f"[{n:04d}] block {b['id']} has sample rate {rate}, expected {sr}")
            audio = trim(audio, sr)
            b["start"] = round(t, 3)
            t += len(audio) / sr
            b["end"] = round(t, 3)
            pause = b["pause_after"] * rng.uniform(1 - jitter, 1 + jitter)
            pieces += [audio, np.zeros(int(round(pause * sr)), dtype=np.float32)]
            t += pause

        (folder / "out").mkdir(exist_ok=True)
        out = folder / "out" / f"chuong-{n:04d}.wav"
        sf.write(str(out), np.concatenate(pieces), sr, subtype="PCM_16")
        script["duration"] = round(t, 3)
        save_json(script_path, script)
        set_status(slug, n, "joined")
        print(f"  [{n:04d}] {out.name}: {t / 60:.1f} min")


if __name__ == "__main__":
    args = chapter_parser(__doc__.splitlines()[0]).parse_args()
    run(args.slug, parse_chapters(args.chapters, args.slug))
