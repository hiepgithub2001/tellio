"""tellio import-pdf on small PDFs built here with PyMuPDF. Run: .venv/bin/python tests/test_pdf.py"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pymupdf  # noqa: E402

from tellio.adapters import storage  # noqa: E402
from tellio.kinds.import_pdf import pdf  # noqa: E402


def make_pdf(path, pages, toc=(), title=""):
    """pages: a list of [(text, font size)] per page; toc: [level, title, page]."""
    document = pymupdf.open()
    for lines in pages:
        page = document.new_page(width=612, height=792)
        y = 90
        for text, size in lines:
            page.insert_text((72, y), text, fontsize=size)
            y += size * 2.5
    document.set_toc([list(entry) for entry in toc])
    document.set_metadata({"title": title})
    document.save(path)
    document.close()
    return path


def line(text, size=12, flags=0, x1=300, y0=0, y1=12):
    return {"spans": [{"text": text, "size": size, "flags": flags}], "bbox": (72, y0, x1, y1)}


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.object(storage, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)
        (self.root / "stories").mkdir()

    def main(self, *argv):
        with patch.object(sys, "argv", ["tellio", *map(str, argv)]):
            pdf.main()

    def test_bookmarks_become_chapters(self):
        source = make_pdf(self.root / "book.pdf", [
            [("Chapter One", 12), ("He walked into the room.", 12)],
            [("It was late at night.", 12)],
            [("Chapter Two", 12), ("The end came quickly.", 12)]],
            toc=[(1, "Chapter One", 1), (2, "Part", 2), (1, "Chapter Two", 3)], title="A Small Book")
        self.main(source, "--slug", "small")
        folder = storage.story_dir("small")
        book = storage.load_json(folder / "book.json")
        self.assertEqual(book["title"], "A Small Book")
        self.assertEqual([(c["title"], c["pdf_pages"]) for c in book["chapters"]],
                         [("Chapter One", [1, 2]), ("Chapter Two", [3, 3])])
        raw = (folder / "chapters/0001/raw.txt").read_text(encoding="utf-8")
        self.assertEqual(raw, "Chapter One\n\nHe walked into the room.\n\nIt was late at night.\n")  # the printed title is dropped
        self.assertTrue(storage.load_json(folder / "chapters/0002/script.json")["blocks"])

    def test_no_outline_is_one_chapter_named_after_the_file(self):
        source = make_pdf(self.root / "my_short-note.pdf", [[("Only one page of text.", 12)]])
        self.main(source, "--slug", "note")
        book = storage.load_json(storage.story_dir("note") / "book.json")
        self.assertEqual((book["title"], len(book["chapters"])), ("my short note", 1))

    def test_errors(self):
        source = make_pdf(self.root / "b.pdf", [[("Text.", 12)], [("More.", 12)]],
                          toc=[(1, "Late", 2), (1, "Early", 1)])
        for argv, message in (([source, "--slug", "Bad Slug"], None),
                              ([source, "--slug", "ok", "--bookmark-level", "0"], None),
                              ([source, "--slug", "ok"], "reading order"),
                              ([source, "--slug", "ok", "--bookmark-level", "2"], "No bookmarks"),
                              ([self.root / "missing.pdf", "--slug", "ok"], "Import failed"),
                              ([source, "--slug", "ok", "--deep-work-layout"], "Lời giới thiệu")):
            with self.assertRaises(SystemExit) as stop, patch("sys.stderr"):
                self.main(*argv)
            self.assertNotEqual(stop.exception.code, 0)
        (self.root / "stories/taken").mkdir()
        with self.assertRaises(ValueError):
            pdf.import_book(source, "taken", None, 1, False, pymupdf)

    def test_empty_chapter_stops(self):
        source = make_pdf(self.root / "e.pdf", [[("Text.", 12)], []], toc=[(1, "One", 1), (1, "Two", 2)])
        with self.assertRaises(ValueError) as stop:
            pdf.import_book(source, "empty", None, 1, False, pymupdf)
        self.assertIn("No chapter text", str(stop.exception))
        self.assertFalse(storage.story_dir("empty").exists())  # nothing half-written

    def test_deep_work_layout(self):
        source = make_pdf(self.root / "dw.pdf", [
            [("INTRO", 30), ("The first paragraph of the introduction.", 12)],
            [("CONCLUSION", 30), ("Last words.", 12)]],
            toc=[(1, "Lời giới thiệu", 1), (1, "Kết luận", 2)])
        pdf.import_book(source, "dw", None, 1, True, pymupdf)
        folder = storage.story_dir("dw")
        self.assertEqual(storage.load_json(folder / "book.json")["title"], pdf.BOOK_TITLE)
        raw = (folder / "chapters/0001/raw.txt").read_text(encoding="utf-8")
        self.assertEqual(raw, "Lời giới thiệu\n\nThe first paragraph of the introduction.\n")


class LayoutTests(unittest.TestCase):
    def test_read_block_notes_superscripts_and_initials(self):
        superscript = pymupdf.TEXT_FONT_SUPERSCRIPT
        note = pdf.read_block([{"spans": [{"text": "3", "size": 10, "flags": 0},
                                          {"text": "A note.", "size": 10, "flags": 0}]}], pymupdf)
        self.assertEqual((note.text, note.note), ("A note.", "3"))
        body = pdf.read_block([{"spans": [{"text": "M ", "size": 30, "flags": 0}, {"text": "ùa thu", "size": 12, "flags": 0},
                                          {"text": "7", "size": 8, "flags": superscript}]},
                               {"spans": [{"text": "đến rồi.", "size": 12, "flags": 0}]}], pymupdf)
        self.assertEqual((body.text, body.note), ("Mùa thu[^7] đến rồi.", ""))

    def test_join_wrapped(self):
        self.assertEqual(pdf.join_wrapped("trans\u00ad", "late"), "translate")
        self.assertEqual(pdf.join_wrapped("well-", "known"), "well-known")
        self.assertEqual(pdf.join_wrapped("two", "words"), "two words")
        self.assertTrue(pdf.printed_heading([line("TITLE", size=30)]))
        self.assertFalse(pdf.printed_heading([line("body")]))

    def test_raw_chapter_moves_notes_to_the_end(self):
        P = pdf.Paragraph
        raw = pdf.raw_chapter("Title", [P("Text with a note[^1]."), P("The note.", "1")])
        self.assertTrue(raw.startswith("Title\n\nText with a note[^1].\n"))
        self.assertTrue(raw.endswith("[^1]: The note.\n"))
        with self.assertRaises(ValueError):
            pdf.raw_chapter("Title", [P("No reference."), P("Orphan note.", "2")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
