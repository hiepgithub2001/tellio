#!/usr/bin/env python3
"""Subtitles (.vtt or .srt, one file or a folder of them) of a book reading -> a Tellio story, ready for run.py.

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
HEADING = re.compile(r"(?:(?<=[.!?:]\s)|^)(Bài h\w{1,2}c|Chương|Phần|Quy tắc(?: số)?)\s+(\d{1,3}|" + "|".join(NUMBER_WORDS)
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


def kind_of(m):
    word = m.group(1).lower()
    return "Bài học" if word.startswith("bài") else "Quy tắc" if word.startswith("quy") else m.group(1).capitalize()


def without_loops(text):
    """Some uploads play the same reading several times over. When the opening words come
    back, keep the first copy, then the last copy from where the first one broke off."""
    w = text.split()
    starts = []
    for k in range(10, min(len(w) - 8, 400), 10):  # speech recognition hears each copy a bit differently
        probe = " ".join(w[k:k + 8])
        found = [m.start() for m in re.finditer(re.escape(probe), text)]
        if len(found) >= 2:
            starts = [f - found[0] for f in found]  # where each copy begins, near enough
            break
    if len(starts) < 2:
        return text
    first, last = text[:starts[1]].split(), text[starts[-1]:]
    for back in range(8, min(len(first), 2000), 8):  # the first copy's last words that the last copy also has
        probe = " ".join(first[-back - 8:-back])
        i = last.find(probe)
        if i >= 0:
            return " ".join(first[:-back - 8]) + " " + last[i:].strip()  # last[i:] starts with the probe
    return " ".join(first)


def find_chapters(text, last=None):
    """[(title, body)] split at in-order headings; the part before the first is 'Mở đầu'.
    last: {kind: number} so far, when one book comes in several files."""
    cuts, last = [], {} if last is None else last
    for m in HEADING.finditer(text):
        word, kind = m.group(2).lower(), kind_of(m)
        n = int(word) if word.isdigit() else NUMBER_WORDS[word]
        if last.get(kind, 0) < n <= last.get(kind, 0) + 2:  # in order; one missed heading is allowed
            cuts.append((m, n))
            last[kind] = n
    if not cuts:
        return []
    parts = [("Mở đầu", text[:cuts[0][0].start()])]
    for i, (m, n) in enumerate(cuts):
        end = cuts[i + 1][0].start() if i + 1 < len(cuts) else len(text)
        rest = text[m.end():end]
        name = re.split(r"(?<=[.!?])\s", rest, maxsplit=1)[0]
        if len(name.split()) > 14:  # no short heading sentence: keep the label alone
            name = ""
        kind = kind_of(m)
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
    p.add_argument("subtitles", nargs="+", help="one file, or several (or a folder) read in name order as one book")
    p.add_argument("--slug", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--words", type=int, default=2500, help="chapter size when no headings are found")
    p.add_argument("--max-words", type=int, default=5000, help="longer chapters are cut (a heading was missed)")
    p.add_argument("--para", type=int, default=45, help="about this many words per paragraph (one voice block)")
    args = p.parse_args()

    files = sorted(f for a in map(Path, args.subtitles)
                   for f in (a.glob("*.[vs][rt][tt]") if a.is_dir() else [a]))
    chapters, last, words = [], {}, 0
    for f in files:  # each file starts a chapter; headings inside it start more
        text = without_loops(subtitle_text(f))
        words += len(text.split())
        found = find_chapters(text, last)
        if found and found[0][0] == "Mở đầu" and len(files) > 1:
            found[0] = (None, found[0][1])
        chapters += found or ([(None, text)] if len(files) > 1 else by_length(text, args.words))
    chapters = cap_length(chapters, args.max_words)
    folder = story_dir(args.slug)
    if len(files) == 1 and files[0].resolve().parent != folder.resolve():
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(files[0], folder / ("source" + files[0].suffix))
    source = files[0].name if len(files) == 1 else f"{len(files)} files from {files[0].parent.name}/"
    write_story(args.slug, args.title, chapters, source, args.para)


def write_story(slug, title, chapters, source, para=45):
    """[(title or None, text)] -> stories/<slug>/book.json and chapters/NNNN/raw.txt."""
    folder = story_dir(slug)
    if (folder / "chapters").exists():
        raise SystemExit(f"{folder}/chapters already exists: remove it first to rebuild")
    (folder / "chapters").mkdir(parents=True)
    book = {"slug": slug, "title": title, "source": source, "chapters": []}
    for n, (name, body) in enumerate(chapters, 1):
        name = name or f"Phần {n}"
        ch = folder / "chapters" / f"{n:04d}"
        ch.mkdir()
        body = "\n".join(paragraphs(body, para))
        (ch / "raw.txt").write_text(f"{name}\n\n{body}\n", encoding="utf-8")
        book["chapters"].append({"n": n, "title": name, "status": "fetched"})
        print(f"  [{n:04d}] {len(body.split()):>6} words  {name[:70]}")
    save_json(folder / "book.json", book)
    (folder / "source.txt").write_text(
        f"source: {source} (subtitles)\nmade: {time.strftime('%Y-%m-%d %H:%M')}\n"
        "note: subtitles from speech recognition: check names and numbers in clean.txt before voicing.\n",
        encoding="utf-8")
    print(f"{len(chapters)} chapter(s) -> {folder}")


if __name__ == "__main__":
    main()
