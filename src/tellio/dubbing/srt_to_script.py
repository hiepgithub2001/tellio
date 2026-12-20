#!/usr/bin/env python3
"""Film script: a film's Vietnamese .srt -> films/<film>/script.json

One block per spoken subtitle, with three times:
  cue_start  when the subtitle appears: the line is voiced from here
  cue_end    when it disappears (kept for reference)
  slot_end   when the NEXT subtitle appears: the line must be done by then
             (the last line may run until the film ends)

Lines that are not speech are dropped: music marks, sound notes in brackets,
and credit or advert lines from whoever made the subtitle.

Usage:  python src/srt_to_script.py <film>      (after dub.py has written film.json)
"""

import re
import sys

from tellio.adapters.storage import film_dir, load_json, save_json

TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
TAGS = re.compile(r"<[^>]*>|\{[^}]*\}")
NOTES = re.compile(r"\[[^\]]*\]|\([^)]*\)")
SONG = re.compile(r"[♪♫#]")          # a line with a music mark is a song lyric: not voiced
CREDITS = re.compile(
    r"(phụ\s*đề|dịch\s*(bởi|thuật|giả|phụ)|biên\s*dịch|subteam|subscene|opensubtitles|"
    r"www\.|https?://|\.com\b|\.net\b|\.vn\b|facebook|youtube|telegram|"
    r"sync(ed)?\s*(by|and)|resync|translated by|subtitles? by)",
    re.IGNORECASE)


def seconds(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000


def parse_srt(text):
    """-> [(start, end, raw_text)] in time order. Tolerant of BOM, CRLF and bad numbering."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for chunk in re.split(r"\n\s*\n", text):
        lines = chunk.strip("\n").split("\n")
        for i, line in enumerate(lines):
            m = TIME.search(line)
            if m:
                body = "\n".join(lines[i + 1:]).strip()
                if body:
                    cues.append((seconds(*m.groups()[:4]), seconds(*m.groups()[4:]), body))
                break
    cues.sort(key=lambda c: (c[0], c[1]))
    return cues


def clean_cue(raw):
    """Subtitle text -> one line to speak, or None when nothing is speech."""
    if CREDITS.search(raw):
        return None
    lines = []
    for line in TAGS.sub("", raw).replace("\\N", "\n").split("\n"):
        if SONG.search(line):
            continue
        line = NOTES.sub(" ", line)
        speaker = bool(re.match(r"^\s*[-–—]", line))         # "- " marks a speaker change
        line = re.sub(r"^\s*[-–—]+\s*", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if re.search(r"\w", line):
            lines.append((speaker, line))
    if not lines:
        return None
    out = ""
    for speaker, line in lines:          # a new speaker starts a sentence; a wrap does not
        if out and speaker and not re.search(r"[.!?…:;,]$", out):
            out += "."
        out = f"{out} {line}".strip()
    return out


def make_blocks(cues, film_end=None, last_extra=3.0):
    """cues -> blocks. A line's slot ends when the next subtitle appears."""
    kept = [(s, e, t) for s, e, raw in cues if (t := clean_cue(raw))]
    blocks = []
    for i, (s, e, t) in enumerate(kept):
        if i + 1 < len(kept):
            slot_end = kept[i + 1][0]
        else:
            slot_end = film_end if film_end else e + last_extra
        slot_end = max(slot_end, e if i + 1 == len(kept) else s)  # overlapping cues: no negative room
        blocks.append({"id": i + 1, "type": "dialogue", "text": t,
                       "cue_start": round(s, 3), "cue_end": round(e, 3),
                       "slot_end": round(slot_end, 3)})
    return blocks


def read_srt(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1258", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue


def run(film, scene=None):
    """scene=(start, end) in seconds keeps only the lines that appear in it. Their files
    are reused by a later run over the whole film, since a block's file name is its text."""
    folder = film_dir(film)
    info = load_json(folder / "film.json")
    cues = parse_srt(read_srt(info["srt"]))
    blocks = make_blocks(cues, info.get("duration"))
    if scene:
        blocks = [b for b in blocks if scene[0] <= b["cue_start"] < scene[1]]
    path = folder / "script.json"
    old = load_json(path, {}) if path.exists() else {}
    before = {(b["cue_start"], b["text"]): b for b in old.get("blocks", [])}
    for b in blocks:                      # keep retakes already made on a rerun
        prev = before.get((b["cue_start"], b["text"]), {})
        for key in ("take", "take_wavs"):
            if key in prev:
                b[key] = prev[key]
    save_json(path, {"film": film, "srt": info["srt"], "scene": scene, "blocks": blocks})
    print(f"  [{film}] {len(cues)} subtitles → {len(blocks)} lines to voice")
    return blocks


if __name__ == "__main__":
    run(sys.argv[1])
