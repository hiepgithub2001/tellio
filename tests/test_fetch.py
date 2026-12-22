"""tellio fetch-truyenfull against a fake site (adapters.web replaced). Run: .venv/bin/python tests/test_fetch.py"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio.adapters import web  # noqa: E402
from tellio.kinds.fetch_truyenfull import truyenfull  # noqa: E402

SITE = "https://site.test/quan-khi/"


def listing(links, pages=1):
    items = "".join(f'<li><a href="{link}">{link}</a></li>' for link in links)
    return (f'<html><head><meta property="og:image" content="/cover.png"></head><body>'
            f'<h1>Quan\u200b Khí</h1><ul>{items}</ul><input id="total-page" value="{pages}"></body></html>')


def chapter(title, body):
    return (f'<html><body><a class="chapter-title">{title}</a><div id="chapter-c">{body}'
            f'<script>ads()</script><div class="ads">buy</div></div></body></html>')


def png():
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (20, 30), "#123456").save(out, "PNG")
    return out.getvalue()


class FetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pages = {
            SITE: listing(["chuong-1/", "chuong-2-1/", "chuong-2-2/"], pages=2),
            SITE + "trang-2/": listing(["chuong-3/", "chuong-1/"]),
            SITE + "chuong-1/": chapter("Chương 1: Mở đầu", "<p>Dòng một.</p><p>Dòng hai.</p>"),
            SITE + "chuong-2-1/": chapter("Chương 2-1: Đường xa (1)", "<p>Phần đầu.</p>"),
            SITE + "chuong-2-2/": chapter("Chương 2-2: Đường xa (2)", "<p>Phần sau.</p>"),
            SITE + "chuong-3/": chapter("Chương 3: Cuối", "<p>Hết.</p>"),
        }
        self.requests = []
        for p in (patch.object(truyenfull, "ROOT", self.root), patch.object(web, "page", self.page),
                  patch.object(web, "file", lambda url, session=None, referer=None: png()),
                  patch.object(web, "session", lambda: None), patch.object(truyenfull.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)

    def page(self, url, session, tries=1):
        self.requests.append(url)
        if isinstance(self.pages.get(url), Exception):
            raise self.pages[url]
        if url not in self.pages:
            raise web.Error(f"404 {url}")
        return self.pages[url]

    def fetch(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "argv", ["tellio", SITE, "quan-khi", "--delay", "0", *argv]):
            truyenfull.main()
        return out.getvalue()

    def story(self):
        return self.root / "stories/quan-khi"

    def test_every_page_and_parts_joined(self):
        self.fetch("--all")
        book = json.loads((self.story() / "book.json").read_text(encoding="utf-8"))
        self.assertEqual(book["title"], "Quan Khí")
        self.assertEqual([(c["n"], c["title"]) for c in book["chapters"]],
                         [(1, "Chương 1: Mở đầu"), (2, "Chương 2: Đường xa"), (3, "Chương 3: Cuối")])
        self.assertEqual((book["source_chapter_count"], book["source_chapter_pages"]), (3, 4))
        self.assertEqual(book["chapters"][1]["parts"], [SITE + "chuong-2-1/", SITE + "chuong-2-2/"])
        raw = (self.story() / "chapters/0002/raw.txt").read_text(encoding="utf-8")
        self.assertEqual(raw, "Chương 2: Đường xa\n\nPhần đầu.\nPhần sau.\n")
        self.assertNotIn("ads", (self.story() / "chapters/0001/raw.txt").read_text(encoding="utf-8"))
        self.assertTrue((self.story() / "cover-source.jpg").is_file())
        self.assertIn("host: site.test", (self.story() / "source.txt").read_text(encoding="utf-8"))

    def test_three_workers_save_the_same_book_in_order(self):
        self.assertIn("3 at a time", self.fetch("--all", "--workers", "3"))
        book = json.loads((self.story() / "book.json").read_text(encoding="utf-8"))
        self.assertEqual([c["n"] for c in book["chapters"]], [1, 2, 3])
        raw = (self.story() / "chapters/0002/raw.txt").read_text(encoding="utf-8")
        self.assertEqual(raw, "Chương 2: Đường xa\n\nPhần đầu.\nPhần sau.\n")

    def test_rerun_fetches_only_new_chapters(self):
        self.fetch()
        self.requests.clear()
        self.fetch("--all")
        self.assertEqual(self.requests, [SITE, SITE + "trang-2/", SITE + "chuong-3/"])
        self.requests.clear()
        self.fetch("--max", "1", "--refetch")
        self.assertEqual(self.requests, [SITE, SITE + "chuong-1/"])

    def test_failed_chapters_are_reported_and_rerun_resumes(self):
        self.pages[SITE + "chuong-1/"] = web.Error("timeout")
        with self.assertRaises(SystemExit) as stop:
            self.fetch()
        self.assertEqual(stop.exception.code, 1)
        self.assertFalse((self.story() / "chapters/0001/raw.txt").exists())

    def test_five_failures_in_a_row_stop(self):
        self.pages[SITE] = listing([f"chuong-{n}/" for n in range(11, 18)])
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            with patch.object(sys, "argv", ["tellio", SITE, "quan-khi", "--delay", "0"]):
                truyenfull.main()
        self.assertIn("5 failures in a row, stopping", out.getvalue())
        self.assertNotIn(SITE + "chuong-16/", self.requests)

    def test_empty_page_and_garbled_text(self):
        garbled = "Ch∆∞∆°ng 1".encode("utf-8").decode("utf-8")
        self.pages[SITE] = listing(["chuong-1/", "chuong-2/"])
        self.pages[SITE + "chuong-1/"] = chapter(garbled, "<p>Ch∆∞∆°ng</p>")
        self.pages[SITE + "chuong-2/"] = "<html><body><h2>Chương 2</h2></body></html>"
        with self.assertRaises(SystemExit):
            self.fetch()
        raw = (self.story() / "chapters/0001/raw.txt").read_text(encoding="utf-8")
        self.assertEqual(raw, "Chương 1\n\nChương\n")

    def test_bad_slug_no_links_and_no_cover(self):
        with self.assertRaises(SystemExit), patch.object(sys, "argv", ["tellio", SITE, "Bad Slug"]):
            truyenfull.main()
        self.pages[SITE] = "<html><body><h1>T</h1></body></html>"
        with self.assertRaises(SystemExit) as stop:
            self.fetch()
        self.assertIn("No chapter links", str(stop.exception))
        story = self.root / "s"
        story.mkdir()
        out = io.StringIO()
        with redirect_stdout(out):
            truyenfull.save_cover("<html></html>", SITE, story, None)
            with patch.object(web, "file", lambda *a, **k: b"not a picture"):
                truyenfull.save_cover(listing([]), SITE, story, None)
        self.assertIn("No cover image", out.getvalue())
        self.assertIn("Cover not saved", out.getvalue())

    def test_inspect(self):
        self.pages[SITE] = listing(["chuong-1/"]).replace("<ul>", f'<div id="big">{"chữ " * 100}</div><ul>')
        out = self.fetch("--inspect")
        self.assertIn("Chapter links found: 1", out)
        self.assertIn("big", out)

    def test_volume_numbering(self):
        links = ["https://s/quyen-1-chuong-1/", "https://s/quyen-1-chuong-2/", "https://s/quyen-2-chuong-1/"]
        self.assertEqual(list(truyenfull.group_chapter_links(links)), [1, 2, 3])
        self.assertEqual(truyenfull.total_pages('<div class="pagination"><a href="/x/trang-7/">7</a></div>'), 7)
        self.assertEqual(truyenfull.repair("plain"), "plain")


if __name__ == "__main__":
    unittest.main(verbosity=2)
