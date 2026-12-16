#!/usr/bin/env python3
"""Subtitles (.vtt or .srt) of a book reading -> a Tellio story, ready for run.py.

Writes stories/<slug>/book.json and chapters/NNNN/raw.txt, the same layout
fetch_story.py makes, so clean.py and split.py then make each script.json.

Chapters start at headings such as "Bài học 3" / "Chương 3" / "Phần 3" (digits or
Vietnamese number words) that begin a sentence and come in order; the text before
the first heading is chapter 1 ("Mở đầu"). With no headings found, chapters are
cut every --words words at a sentence end. A chapter over --max-words (a heading the
speech recognition garbled) is cut too, and its extra parts are titled "Phần N".
Paragraphs are ~--para words.

Usage:  python src/vtt_to_story.py book.vi.vtt --slug tam-ly-hoc-ve-tien --title "Tâm Lý Học Về Tiền"
"""

import argparse
import html
import re
import shutil
import time
from pathlib import Path

from common import save_json, story_dir

NUMBER_WORDS = {"một": 1, "hai": 2, "ba": 3, "bả": 3, "bốn": 4, "tư": 4, "năm": 5, "sáu": 6, "bảy": 7,
                "tám": 8, "chín": 9, "ín": 9, "mười": 10}
HEADING = re.compile(r"(?:(?<=[.!?:]\s)|^)(Bài h\w{1,2}c|Chương|Phần)\s+(\d{1,3}|" + "|".join(NUMBER_WORDS)
                     + r")\b\s*[,.:]?\s*", re.IGNORECASE)
# lines that talk to the video's viewers, not part of the book
CHANNEL_TALK = re.compile(r"đăng ký kênh|bấm like|nhấn like|nút chuông|subscribe|trong video này", re.IGNORECASE)


def subtitle_text(path):
    """Every spoken line once, in order: cue numbers, times, tags and repeats dropped."""
    lines, last = [], None
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if (not line or "-->" in line or line.isdigit() or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE"))):
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if line and line != last:  # auto captions often repeat the line before
            lines.append(line)
            last = line
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-ZÀ-Ỹ\"“0-9])", text) if s]


def find_chapters(text):
    """[(title, body)] split at in-order headings; the part before the first is 'Mở đầu'."""
    cuts, last = [], 0
    for m in HEADING.finditer(text):
        word = m.group(2).lower()
        n = int(word) if word.isdigit() else NUMBER_WORDS[word]
        if last < n <= last + 2:  # in order; one missed heading is allowed
            cuts.append((m, n))
            last = n
    if not cuts:
        return []
    parts = [("Mở đầu", text[:cuts[0][0].start()])]
    for i, (m, n) in enumerate(cuts):
        end = cuts[i + 1][0].start() if i + 1 < len(cuts) else len(text)
        rest = text[m.end():end]
        name = re.split(r"(?<=[.!?])\s", rest, maxsplit=1)[0]
        if len(name.split()) > 14:  # no short heading sentence: keep the label alone
            name = ""
        kind = "Bài học" if m.group(1).lower().startswith("bài") else m.group(1).capitalize()
        name = name.rstrip(".!?:")
        title = f"{kind} {n}: {name[:1].upper()}{name[1:]}" if name else f"{kind} {n}"
        parts.append((title, rest[len(name):].lstrip(".!?: ") if name else rest))
    return [(t, b) for t, b in parts if b.strip()]


def by_length(text, words):
    parts, cur, count = [], [], 0
    for s in sentences(text):
        cur.append(s)
        count += len(s.split())
        if count >= words:
            parts.append(" ".join(cur))
            cur, count = [], 0
    if cur:
        parts.append(" ".join(cur))
    return [(f"Phần {i}", p) for i, p in enumerate(parts, 1)]


def cap_length(chapters, max_words):
    """A chapter whose next headings were missed runs long: cut it at sentence ends.
    The extra parts get a plain title, so no lesson is named wrongly."""
    out = []
    for title, body in chapters:
        words = len(body.split())
        parts = -(-words // max_words)  # ceil: equal parts, none tiny
        pieces = by_length(body, -(-words // parts)) if parts > 1 else [(title, body)]
        out.append((title, pieces[0][1]))
        out += [(None, b) for _, b in pieces[1:]]
    return out


def paragraphs(text, para_words):
    out, cur = [], []
    for s in sentences(text):
        if CHANNEL_TALK.search(s):
            continue
        cur.append(s)
        if sum(len(x.split()) for x in cur) >= para_words:
            out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("subtitles")
    p.add_argument("--slug", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--words", type=int, default=2500, help="chapter size when no headings are found")
    p.add_argument("--max-words", type=int, default=5000, help="longer chapters are cut (a heading was missed)")
    p.add_argument("--para", type=int, default=45, help="about this many words per paragraph (one voice block)")
    args = p.parse_args()

    text = subtitle_text(args.subtitles)
    chapters = cap_length(find_chapters(text) or by_length(text, args.words), args.max_words)
    folder = story_dir(args.slug)
    if (folder / "chapters").exists():
        raise SystemExit(f"{folder}/chapters already exists: remove it first to rebuild")
    (folder / "chapters").mkdir(parents=True)
    shutil.copy(args.subtitles, folder / ("source" + Path(args.subtitles).suffix))

    book = {"slug": args.slug, "title": args.title, "source": Path(args.subtitles).name, "chapters": []}
    for n, (title, body) in enumerate(chapters, 1):
        title = title or f"Phần {n}"
        ch = folder / "chapters" / f"{n:04d}"
        ch.mkdir()
        body = "\n".join(paragraphs(body, args.para))
        (ch / "raw.txt").write_text(f"{title}\n\n{body}\n", encoding="utf-8")
        book["chapters"].append({"n": n, "title": title, "status": "fetched"})
        print(f"  [{n:04d}] {len(body.split()):>5} words  {title[:60]}")
    save_json(folder / "book.json", book)
    (folder / "source.txt").write_text(
        f"source: {Path(args.subtitles).name} (subtitles)\nmade: {time.strftime('%Y-%m-%d %H:%M')}\n"
        "note: subtitles from speech recognition: check names and numbers in clean.txt before voicing.\n",
        encoding="utf-8")
    print(f"{len(chapters)} chapter(s), {len(text.split())} words -> {folder}\n"
          f"next: python src/run.py {args.slug} --chapters 1 --video-only")


if __name__ == "__main__":
    main()
