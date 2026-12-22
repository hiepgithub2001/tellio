#!/usr/bin/env python3
"""Cleaner: chapters/NNNN/raw.txt -> clean.txt

Makes the text safe and tidy for the voice:
  - removes invisible characters, links and the site's watermark, fixes spacing and quotes
  - marks dialogue lines with one sign: "— "
  - turns scene-break lines (***, ---, ...) into one "***" line
  - applies config/abbreviations.json (whole words only)

Numbers, money, dates, times and common abbreviations (UBND, TP.HCM) are NOT
converted here: VieNeu's own normalizer already reads them correctly. Add a word
to abbreviations.json only when you hear VieNeu read it wrongly.

Usage:  tellio clean <slug> [--chapters 1-2]
"""

import re
import unicodedata

from tellio.shared import SCENE_MARK

from tellio.adapters.storage import chapter_dir, parse_chapters, set_status

from tellio.shared.arguments import chapter_parser

from tellio.adapters.config import load_config

INVISIBLE = re.compile("[­​-‏  ⁠﻿]")
DIALOGUE = re.compile(r"^[-–—]\s*")
SCENE = re.compile(r"^[\s*\-_~=·•.]{3,}$")
URL = re.compile(r"https?://\S+|www\.\S+")
# The site's own watermark, inside a paragraph and on the next line: "… Bạn đang đọc truyện được copy tại" + "Truyện FULL".
SITE_AD = re.compile(r"\s*Bạn đang đọc truyện(?: được (?:copy|lấy))? tại\s*$", re.I)
SITE_NAME = re.compile(r"^(?:Truyện\s*FULL|T\.r\.u\.y\.e\.n\.y\.y)$", re.I)
QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "‘": "'", "’": "'"})
FOOTNOTE_SECTION = "\n<!-- footnotes -->\n"
FOOTNOTE_REFERENCE = re.compile(r"\[\^(\d+)\]")


def apply_abbreviations(line, abbreviations):
    for short in sorted(abbreviations, key=len, reverse=True):
        line = re.sub(rf"(?<!\w){re.escape(short)}(?!\w)", abbreviations[short], line)
    return line


def clean_text(raw, abbreviations):
    # PDF imports keep source notes at the end of raw.txt, outside the main reading.
    raw, has_footnotes, _ = raw.partition(FOOTNOTE_SECTION)
    if has_footnotes:
        raw = FOOTNOTE_REFERENCE.sub("", raw)
    text = unicodedata.normalize("NFC", raw)
    text = INVISIBLE.sub("", text).replace(" ", " ")
    out = []
    for line in text.splitlines():
        line = SITE_AD.sub("", URL.sub("", line))
        if SITE_NAME.match(line.strip()):
            continue
        line = re.sub(r"[ \t]+", " ", line).strip()
        if not line:
            continue
        if SCENE.match(line):
            if out and out[-1] != SCENE_MARK:
                out.append(SCENE_MARK)
            continue
        is_dialogue = bool(DIALOGUE.match(line)) and bool(out)  # never the title
        if is_dialogue:
            line = DIALOGUE.sub("", line)
            if not line:
                continue
        line = apply_abbreviations(line.translate(QUOTES), abbreviations)
        out.append(("— " if is_dialogue else "") + line)
    while out and out[-1] == SCENE_MARK:
        out.pop()
    return "\n".join(out) + "\n"


def run(slug, chapters):
    abbreviations = load_config("abbreviations.json")
    for n in chapters:
        folder = chapter_dir(slug, n)
        raw = (folder / "raw.txt").read_text(encoding="utf-8")
        clean = clean_text(raw, abbreviations)
        (folder / "clean.txt").write_text(clean, encoding="utf-8")
        set_status(slug, n, "cleaned")
        print(f"  [{n:04d}] clean.txt: {len(clean.splitlines())} lines, {len(clean)} characters")


if __name__ == "__main__":
    args = chapter_parser(__doc__.splitlines()[0]).parse_args()
    run(args.slug, parse_chapters(args.chapters, args.slug))
