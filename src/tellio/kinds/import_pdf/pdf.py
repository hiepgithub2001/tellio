#!/usr/bin/env python3
"""Convert a PDF with selectable text into a Tellio story.

Install the optional dependency with: python -m pip install pymupdf
Run: tellio import-pdf book.pdf --slug my-book
Each chapter gets raw.txt, clean.txt, and script.json.
"""

import argparse
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
import re
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory

from tellio.shared.clean import FOOTNOTE_REFERENCE, FOOTNOTE_SECTION, clean_text
from tellio.adapters.config import load_config
from tellio.adapters.storage import save_json, story_dir
from tellio.shared.split import make_blocks


BOOK_TITLE = "Deep Work - Làm Ra Làm Chơi Ra Chơi"
WATERMARK = "https://thuviensach.vn"


@dataclass
class Paragraph:
    text: str
    note: str = ""


def deep_work_blocks(page, mupdf):
    flags = mupdf.TEXTFLAGS_DICT & ~mupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", sort=True, flags=flags)["blocks"]:
        lines = [
            line for line in block["lines"]
            if (text := "".join(span["text"] for span in line["spans"]).strip())
            and text != WATERMARK
        ]
        if lines:
            yield lines


def printed_heading(lines):
    return all(span["size"] >= 26 for line in lines for span in line["spans"] if span["text"].strip())


def join_wrapped(left, right):
    if left.endswith("\u00ad"):
        return left[:-1] + right
    return left + ("" if left.endswith("-") else " ") + right


def read_block(lines, mupdf):
    first = lines[0]["spans"][0]
    # The printed note number is at the left margin. In-text references use a superscript.
    number = first["text"].strip()
    note = number if first["size"] < 13 and number.isdecimal() else ""
    text = ""
    for index, line in enumerate(lines):
        spans = []
        for position, span in enumerate(line["spans"]):
            word = span["text"]
            if position == 0:
                if index == 0 and note:
                    continue
                if span["size"] >= 26 and len(word.strip()) == 1:
                    word = word.strip()  # Large initial letter, including M ùa in Rule 4.
            if span["flags"] & mupdf.TEXT_FONT_SUPERSCRIPT and word.strip().isdecimal():
                word = f"[^{word.strip()}]"
            spans.append(word)
        line_text = " ".join("".join(spans).split())
        if line_text:
            text = join_wrapped(text, line_text) if text else line_text
    return Paragraph(unicodedata.normalize("NFC", text), note)


def deep_work_paragraphs(document, start, stop, mupdf):
    paragraphs = []
    previous_line = None
    for page in document.pages(start, stop):
        for index, lines in enumerate(deep_work_blocks(page, mupdf)):
            if page.number == start and printed_heading(lines):
                continue  # The bookmark supplies the complete chapter title.
            paragraph = read_block(lines, mupdf)
            if previous_line and not paragraph.note:
                # Column ends at x=534 on the 612 pt page. Rejoin across a page turn
                # or the small layout break after a chapter's large initial letter.
                reaches_margin = previous_line["bbox"][2] >= page.rect.width - 81
                before_paragraph_break = not previous_line["spans"][-1]["text"].endswith("\n")
                gap = lines[0]["bbox"][1] - previous_line["bbox"][3]
                if reaches_margin and before_paragraph_break and (index == 0 or 0 <= gap < 12):
                    last = paragraphs[-1]
                    last.text = join_wrapped(last.text, paragraph.text)
                else:
                    paragraphs.append(paragraph)
            else:
                paragraphs.append(paragraph)
            previous_line = lines[-1]
    return paragraphs


def read_paragraphs(document, start, stop, title):
    paragraphs = []
    for page in document.pages(start, stop):
        for _x0, _y0, _x1, _y1, text, _number, kind in page.get_text("blocks", sort=True):
            if kind == 0 and text.strip():
                paragraph = " ".join(text.split())
                paragraphs.append(Paragraph(unicodedata.normalize("NFC", paragraph)))
    if paragraphs and paragraphs[0].text.casefold() == title.casefold():
        paragraphs.pop(0)  # The bookmark supplies the chapter title.
    return paragraphs


def chapter_ranges(document, title, bookmark_level, deep_work_layout, mupdf):
    outline = document.get_toc()
    bookmarks = [(name.strip(), page - 1) for level, name, page in outline if level == bookmark_level and page > 0]
    stop = len(document)
    if deep_work_layout:
        if not bookmarks or bookmarks[0][0] != "Lời giới thiệu" or bookmarks[-1][0] != "Kết luận":
            raise ValueError("The Deep Work layout expects bookmarks from Lời giới thiệu through Kết luận")
        final_blocks = list(deep_work_blocks(document[-1], mupdf))
        if final_blocks and read_block(final_blocks[0], mupdf).text == "Table of Contents":
            stop -= 1
    if not bookmarks:
        if outline:
            raise ValueError(f"No bookmarks with page destinations at level {bookmark_level}")
        bookmarks = [(title, 0)]
    for (chapter_title, start), (_, end) in pairwise([*bookmarks, ("", stop)]):
        if not 0 <= start < end <= stop:
            raise ValueError(f"Bookmarks at level {bookmark_level} must start on distinct pages in reading order "
                             f"(check {chapter_title!r})")
        yield chapter_title, start, end


def raw_chapter(title, paragraphs):
    body = [p.text for p in paragraphs if not p.note]
    notes = [p for p in paragraphs if p.note]
    raw = "\n\n".join([title, *body]) + "\n"
    if Counter(FOOTNOTE_REFERENCE.findall(raw)) != Counter(p.note for p in notes):
        raise ValueError(f"Footnote text and references do not match in {title!r}")
    if notes:
        raw += FOOTNOTE_SECTION + "\n".join(f"[^{p.note}]: {p.text}" for p in notes) + "\n"
    return raw


def import_book(pdf, slug, title, bookmark_level, deep_work_layout, mupdf):
    destination = story_dir(slug)
    if destination.exists():
        raise ValueError(f"{destination} already exists. Use a different --slug for a new import.")

    abbreviations = load_config("abbreviations.json")
    pauses = load_config("pauses.json")
    # Publish the complete story together, after extraction and script generation succeed.
    with mupdf.open(pdf) as document, TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp) / slug
        if not title:
            title = BOOK_TITLE if deep_work_layout else (document.metadata.get("title") or "").strip()
        title = title or pdf.stem.replace("-", " ").replace("_", " ")
        book = {"slug": slug, "title": title, "source": pdf.name, "chapters": [], "pdf_pages": len(document)}
        ranges = chapter_ranges(document, title, bookmark_level, deep_work_layout, mupdf)
        for number, (chapter_title, start, stop) in enumerate(ranges, 1):
            if deep_work_layout:
                paragraphs = deep_work_paragraphs(document, start, stop, mupdf)
            else:
                paragraphs = read_paragraphs(document, start, stop, chapter_title)
            divider = deep_work_layout and chapter_title.startswith("PHẦN ")
            if not paragraphs and not divider:
                raise ValueError(f"No chapter text on PDF pages {start + 1}–{stop} for {chapter_title!r}")
            raw = raw_chapter(chapter_title, paragraphs)
            clean = clean_text(raw, abbreviations)
            blocks = make_blocks(clean, pauses)
            chapter = folder / "chapters" / f"{number:04d}"
            chapter.mkdir(parents=True)
            (chapter / "raw.txt").write_text(raw, encoding="utf-8")
            (chapter / "clean.txt").write_text(clean, encoding="utf-8")
            save_json(chapter / "script.json", {"chapter": number, "title": blocks[0]["text"], "blocks": blocks})
            book["chapters"].append({"n": number, "title": chapter_title, "status": "split",
                                     "pdf_pages": [start + 1, stop]})
            print(f"[{number:04d}] PDF {start + 1}–{stop}, {len(blocks):3} blocks  {chapter_title}")

        save_json(folder / "book.json", book)
        folder.rename(destination)
    print(f"Imported {len(book['chapters'])} sections to {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pdf", type=Path, help="path to a PDF with selectable text")
    parser.add_argument("--slug", required=True, help="new story folder under stories/")
    parser.add_argument("--title", help="override the title from the PDF metadata or filename")
    parser.add_argument("--bookmark-level", type=int, default=1, help="PDF outline level to import (default: 1)")
    parser.add_argument("--deep-work-layout", action="store_true",
                        help="use the original Deep Work PDF's layout and footnote handling")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.slug):
        parser.error("--slug must contain lowercase letters or digits separated by hyphens")
    if args.bookmark_level < 1:
        parser.error("--bookmark-level must be at least 1")
    if not args.pdf.is_file():
        parser.exit(1, f"Import failed: no such file: {args.pdf}\n")  # PyMuPDF's own error is not an OSError
    try:
        import pymupdf
    except ImportError:
        parser.exit(1, "Install PyMuPDF with: python -m pip install pymupdf\n")
    try:
        import_book(args.pdf, args.slug, args.title, args.bookmark_level, args.deep_work_layout, pymupdf)
    except (OSError, ValueError, pymupdf.FileDataError) as exc:
        parser.exit(1, f"Import failed: {exc}\n")


if __name__ == "__main__":
    main()
