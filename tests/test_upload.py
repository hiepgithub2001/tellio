"""tellio upload / publish and the YouTube adapter against a fake YouTube API. Run: .venv/bin/python tests/test_upload.py"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httplib2  # noqa: E402
from googleapiclient.errors import HttpError  # noqa: E402

from fakes import FakeYouTube, http_error, make_mp4  # noqa: E402
from tellio.adapters import storage, studio_browser, youtube  # noqa: E402
from tellio.kinds.ytb_clip_upload import publish, uploader  # noqa: E402
from tellio.shared.video import mp4_path, srt_path  # noqa: E402

SRT = "1\n00:00:00,000 --> 00:00:01,000\nMột.\n"


def fake_studio(calls):
    """A stand-in for the YouTube Studio browser that records what it was asked to do."""
    from contextlib import contextmanager

    class Studio:
        def details(self, video_id, thumbnail=None, playlist=None):
            calls.append(("details", video_id, bool(thumbnail), playlist))

        def subtitles(self, video_id, srt):
            calls.append(("subtitles", video_id, Path(srt).suffix))

    @contextmanager
    def connection(url=None):
        yield Studio()
    return connection


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clips = tempfile.TemporaryDirectory()
        cls.clip = make_mp4(Path(cls.clips.name) / "clip.mp4")

    @classmethod
    def tearDownClass(cls):
        cls.clips.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.yt = FakeYouTube()
        for p in (patch.object(storage, "ROOT", self.root), patch.object(youtube, "UPLOAD_LOCK", self.root / "upload.lock"),
                  patch.object(uploader, "login", lambda: self.yt), patch.object(publish, "ROOT", self.root),
                  # The API path unless a test asks for Studio, and never the real Studio browser.
                  patch.object(uploader, "load_config", lambda name, real=uploader.load_config: {
                      **real(name), "metadata_via": "api"}),
                  patch.object(studio_browser, "connection", fake_studio([]))):
            p.start()
            self.addCleanup(p.stop)
        self.slug = "up"
        folder = storage.story_dir(self.slug)
        for n in (1, 2, 3):
            mp4 = mp4_path(self.slug, n)
            mp4.parent.mkdir(parents=True)
            mp4.write_bytes(self.clip.read_bytes())
            srt_path(self.slug, n).write_text(SRT, encoding="utf-8")
        from PIL import Image
        Image.new("RGB", (64, 36)).save(folder / "cover.jpg")
        storage.save_json(folder / "book.json", {"title": "Thử", "chapters": [
            {"n": n, "title": f"Chương {n}", "status": "packaged"} for n in (1, 2, 3)]})

    def book(self):
        return {c["n"]: c for c in storage.load_json(storage.story_dir(self.slug) / "book.json")["chapters"]}

    def quiet(self, fn, *args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            fn(*args, **kwargs)
        return out.getvalue()


class UploadTests(Base):
    def test_one_chapter_goes_up_with_subtitles_thumbnail_and_playlist(self):
        self.quiet(uploader.run, self.slug, [1])
        ch = self.book()[1]
        self.assertEqual((ch["youtube_id"], ch["status"]), ("vid1", "uploaded"))
        self.assertTrue(ch["youtube_captions"] and ch["youtube_thumbnail"] and ch["youtube_playlist"])
        self.assertEqual(ch["youtube_playlist_ids"], [uploader.load_config("youtube.json")["books_playlist_id"]])
        self.assertEqual(self.yt.names(), ["videos.insert", "thumbnails.set", "playlistItems.list",
                                           "playlistItems.insert", "captions.insert"])
        self.yt.calls.clear()
        self.assertIn("already on YouTube", self.quiet(uploader.run, self.slug, [1]))
        self.assertEqual(self.yt.calls, [])

    def test_a_group_is_joined_into_one_video(self):
        self.quiet(uploader.run, self.slug, [1, 2])
        book = self.book()
        self.assertEqual((book[1]["youtube_id"], book[2]["youtube_id"]), ("vid1", "vid1"))
        self.assertEqual(book[1]["youtube_start"], 0.0)
        self.assertAlmostEqual(book[2]["youtube_start"], 2.0, delta=0.2)
        body = dict(self.yt.calls)["videos.insert"]["body"]
        self.assertIn("Chương 1", body["snippet"]["description"])
        self.assertEqual(list((storage.story_dir(self.slug) / "groups").iterdir()), [])  # joined files removed

    def test_dry_run_sends_nothing(self):
        out = self.quiet(uploader.run, self.slug, [1, 2, 3], dry_run=True, group=2)
        self.assertIn("2 video(s), 3 chapter(s) would be uploaded", out)
        self.assertEqual(self.yt.calls, [])

    def test_skips_mixed_and_unrendered_groups(self):
        storage.save_chapters(self.slug, [dict(self.book()[1], youtube_id="old")])
        mp4_path(self.slug, 3).unlink()
        out = self.quiet(uploader.run, self.slug, [1, 2, 3], group=2)
        self.assertIn("already in another video", out)
        self.assertIn("no mp4 for chapter(s) [3]", out)
        self.assertEqual(self.yt.calls, [])

    def test_daily_quota_stops_with_a_message(self):
        self.yt.replies["videos.insert"] = http_error(403, b"quotaExceeded")
        with self.assertRaises(SystemExit) as stop:
            self.quiet(uploader.run, self.slug, [1])
        self.assertIn("API quota", str(stop.exception))
        self.yt.replies["videos.insert"] = http_error(400, b"uploadLimitExceeded")
        with self.assertRaises(SystemExit) as stop:
            self.quiet(uploader.run, self.slug, [1])
        self.assertIn("upload cap", str(stop.exception))
        self.yt.replies["videos.insert"] = http_error(500)
        with self.assertRaises(HttpError):
            self.quiet(uploader.run, self.slug, [1])

    def test_subtitles_go_last_so_a_spent_quota_leaves_only_them(self):
        # 22 Dec: captions.insert (400 units) hit the daily quota after the video was up. Everything cheaper is
        # done first, so the video is already in its playlist; the next day only the subtitles are sent.
        self.yt.replies["captions.insert"] = http_error(403, b"quotaExceeded")
        with self.assertRaises(SystemExit):
            self.quiet(uploader.run, self.slug, [1])
        ch = self.book()[1]
        self.assertEqual(ch["youtube_id"], "vid1")
        self.assertTrue(ch["youtube_thumbnail"] and ch["youtube_playlist"])
        self.assertFalse(ch.get("youtube_captions"))
        del self.yt.replies["captions.insert"]
        self.yt.calls.clear()
        self.quiet(uploader.run, self.slug, [1])
        self.assertEqual(self.yt.names(), ["captions.insert"])
        self.assertTrue(self.book()[1]["youtube_captions"])

    def test_a_clip_job_uploads_only_the_video(self):
        book = storage.load_json(storage.story_dir(self.slug) / "book.json")
        ch = self.book()[1]
        self.quiet(uploader.upload_video, self.yt, self.slug, book, [ch], [0.0], uploader.load_config("youtube.json"),
                   "private", strict_metadata=True, with_metadata=False)
        self.assertIn("videos.insert", self.yt.names())
        self.assertFalse({"thumbnails.set", "captions.insert", "playlistItems.list", "playlistItems.insert"}
                         & set(self.yt.names()), "playlist, thumbnail and subtitles are the Studio job's")
        self.assertTrue(ch["youtube_id"])
        self.assertFalse(ch.get("youtube_playlist"))
        self.assertFalse(ch.get("youtube_thumbnail") or ch.get("youtube_captions") or ch.get("status") == "uploaded")

    def test_studio_sets_thumbnail_and_subtitles_without_api_quota(self):
        calls = []
        cfg = dict(uploader.load_config("youtube.json"), metadata_via="studio")
        book = storage.load_json(storage.story_dir(self.slug) / "book.json")
        ch = self.book()[1]
        with patch.object(studio_browser, "connection", fake_studio(calls)):
            self.quiet(uploader.upload_video, self.yt, self.slug, book, [ch], [0.0], cfg, "private",
                       strict_metadata=True)
        self.assertEqual(calls, [("details", "vid1", True, None), ("subtitles", "vid1", ".srt")])
        self.assertNotIn("thumbnails.set", self.yt.names())
        self.assertNotIn("captions.insert", self.yt.names())
        self.assertTrue(ch["youtube_thumbnail"] and ch["youtube_captions"] and ch["youtube_playlist"])

    def test_long_video_needs_a_verified_channel(self):
        self.yt.replies["channels.list"] = {"items": [{"status": {"longUploadsStatus": "eligible"}}]}
        with patch.object(uploader, "mp4_seconds", lambda path: 1000.0), self.assertRaises(SystemExit) as stop:
            self.quiet(uploader.run, self.slug, [1])
        self.assertIn("over 15 min", str(stop.exception))

    def test_another_upload_running(self):
        with youtube.upload_lock() as locked:
            self.assertTrue(locked)
            with self.assertRaises(SystemExit) as stop:
                uploader.run(self.slug, [1])
        self.assertIn("Another upload", str(stop.exception))

    def test_thumbnail_refused_is_skipped_unless_strict(self):
        self.yt.replies["thumbnails.set"] = http_error(403)
        self.assertIn("thumbnail skipped", self.quiet(uploader.run, self.slug, [1]))
        self.assertFalse(self.book()[1].get("youtube_thumbnail"))
        book = storage.load_json(storage.story_dir(self.slug) / "book.json")
        with self.assertRaises(Exception):
            uploader.upload_video(self.yt, self.slug, book, [self.book()[1]], [0.0],
                                  uploader.load_config("youtube.json"), "private", strict_metadata=True)

    def test_strict_metadata_needs_subtitles(self):
        srt_path(self.slug, 1).unlink()
        with self.assertRaises(RuntimeError):
            uploader.upload_video(self.yt, self.slug, {"title": "Thử"}, [self.book()[1]], [0.0],
                                  uploader.load_config("youtube.json"), "private", strict_metadata=True)

    def test_moves_from_the_books_playlist_to_the_story_playlist(self):
        cfg = dict(uploader.load_config("youtube.json"), playlist_id="PLstory")
        books = cfg["books_playlist_id"]
        ch = dict(self.book()[1], youtube_id="vid1", status="uploaded", youtube_captions=True, youtube_thumbnail=True,
                  youtube_playlist=True, youtube_playlist_ids=[books])
        self.yt.replies["playlistItems.list"] = [{"items": []}, {"items": [{"id": "entry"}]}]
        self.quiet(uploader.upload_video, self.yt, self.slug, {"title": "Thử"}, [ch], [0.0], cfg, "private")
        self.assertEqual(ch["youtube_playlist_ids"], ["PLstory"])
        self.assertIn(("playlistItems.delete", {"id": "entry"}), self.yt.calls)


class AdapterTests(Base):
    def test_existing_subtitle_track_is_reused(self):
        track = {"snippet": {"language": "vi", "name": "Tiếng Việt"}}
        self.yt.replies["captions.list"] = {"items": [track]}
        self.assertIs(youtube.upload_subtitles(self.yt, "v", srt_path(self.slug, 1), check_existing=True), track)
        self.assertEqual(self.yt.names(), ["captions.list"])

    def test_playlist_pages_and_other_channel_playlist(self):
        self.yt.replies["playlists.list"] = [{"items": [{"id": "books"}, {"id": "a"}], "nextPageToken": "p2"},
                                             {"items": [{"id": "b"}]}]
        self.yt.replies["playlistItems.list"] = [{"items": []}, {"items": [{"id": "x"}]}]
        self.assertEqual(youtube.other_channel_playlist(self.yt, "v", "books"), "b")
        pages = [kwargs for name, kwargs in self.yt.calls if name == "playlists.list"]
        self.assertEqual([p.get("pageToken") for p in pages], [None, "p2"])

    def test_daily_limit_and_call(self):
        self.assertTrue(youtube.daily_limit(http_error(403, b"quotaExceeded")))
        self.assertFalse(youtube.daily_limit(http_error(403, b"forbidden")))
        self.yt.replies["channels.list"] = http_error(403, b"quotaExceeded")
        with self.assertRaises(youtube.QuotaExceeded):
            youtube.long_uploads_allowed(self.yt)

    def test_create_playlist_saves_its_id(self):
        config = self.root / "config"
        config.mkdir()
        (config / "youtube.json").write_text("{}", encoding="utf-8")
        self.yt.replies["playlists.insert"] = {"id": "PLnew"}
        with patch.object(youtube, "CONFIG", config), patch.object(youtube, "login", lambda: self.yt):
            self.quiet(youtube.create_playlist, "Thử", "private", "up")
            self.yt.replies["playlists.list"] = {"items": [{"id": "PLold", "snippet": {"title": "Chung"}}]}
            self.quiet(youtube.create_playlist, "Chung", "private")
        saved = json.loads((config / "youtube.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"stories": {"up": {"playlist_id": "PLnew"}}, "playlist_id": "PLold"})

    def test_resumable_upload_sessions(self):
        video = mp4_path(self.slug, 1)
        stat = video.stat()
        remembered = []

        class Http:
            def __init__(self, status, headers=None, body=b"{}"):
                self.reply = (httplib2.Response({"status": status, **(headers or {})}), body)

            def request(self, *args, **kwargs):
                return self.reply

        class Request:
            headers, uri, method, body, body_size = {}, "https://upload", "POST", b"", 0
            resumable = type("Media", (), {"mimetype": lambda self: "video/mp4"})()

        def session(uri=None, size=stat.st_size, mtime=stat.st_mtime_ns):
            return youtube.UploadSession(uri, size, mtime, lambda *a: remembered.append(a), lambda vid: None)

        request = Request()
        request.http = Http(200, {"location": "https://session"})
        self.assertIsNone(youtube.prepare_resumable(request, video, session()))
        self.assertEqual((request.resumable_uri, remembered[0][0]), ("https://session", "https://session"))
        request.http = Http(308, {"range": "bytes=0-99"})
        self.assertIsNone(youtube.prepare_resumable(request, video, session("https://session")))
        self.assertEqual(request.resumable_progress, 100)
        request.http = Http(200, body=b'{"id": "done"}')
        self.assertEqual(youtube.prepare_resumable(request, video, session("https://session")), {"id": "done"})
        for http, sess in ((Http(410), session("u")), (Http(200), session("u", size=1)),
                           (Http(200), youtube.UploadSession("u", 1, 1, None, None))):
            request.http = http
            with self.assertRaises(youtube.UploadUncertain):
                youtube.prepare_resumable(request, video if sess.size != 1 or sess.mtime_ns != 1 else self.root / "gone.mp4", sess)
        request.http = Http(500)
        with self.assertRaises(HttpError):
            youtube.prepare_resumable(request, video, session("u"))

    def test_login_without_a_token(self):
        with patch.object(youtube, "TOKEN", self.root / "token.json"), patch.object(youtube, "CLIENT", self.root / "c.json"):
            with self.assertRaises(RuntimeError):
                youtube.login(interactive=False)
            with self.assertRaises(SystemExit):
                youtube.login()


class PublishTests(Base):
    def setUp(self):
        super().setUp()
        self.rendered, self.uploaded = [], []
        for p in (patch.object(publish.gpu_worker, "render", lambda slug, chapters: self.rendered.append(chapters)),
                  patch.object(publish.upload, "run", lambda slug, chapters, privacy, **kw: self.uploaded.append(chapters)),
                  patch.object(publish.upload, "login", lambda: self.yt)):
            p.start()
            self.addCleanup(p.stop)

    def publish(self, *argv):
        with patch.object(sys, "argv", ["tellio", *argv]):
            return self.quiet(publish.main)

    def test_spec_and_only_story(self):
        self.assertEqual(publish.spec([1, 2, 3, 5, 7, 8]), "1-3,5,7-8")
        self.assertEqual(publish.only_story(), "up")
        storage.story_dir("other").mkdir(parents=True)
        storage.save_json(storage.story_dir("other") / "book.json", {"chapters": []})
        with self.assertRaises(SystemExit):
            publish.only_story()

    def test_groups_render_then_upload(self):
        mp4_path(self.slug, 3).unlink()
        with patch.object(publish.gpu_worker, "render", lambda slug, chapters: (
                self.rendered.append(chapters), mp4_path(slug, 3).write_bytes(b"x"))):
            self.publish("--chapters", "1-3", "--group", "2")
        self.assertEqual((self.rendered, self.uploaded), ([[3]], [[1, 2], [3]]))

    def test_quota_stops_uploads_but_rendering_goes_on(self):
        def run(slug, chapters, privacy, **kw):
            raise SystemExit("quota")
        with patch.object(publish.upload, "run", run), self.assertRaises(SystemExit) as stop:
            self.publish("--chapters", "1-3", "--group", "1")
        self.assertIn("uploads stopped early: quota", str(stop.exception))

    def test_render_failure_and_missing_mp4(self):
        mp4_path(self.slug, 2).unlink()

        def fail(slug, chapters):
            raise OSError("ssh")
        with patch.object(publish.gpu_worker, "render", fail), self.assertRaises(SystemExit) as stop:
            self.publish("--chapters", "1-2")
        self.assertIn("Rendering stopped (0 of 1", str(stop.exception))
        with self.assertRaises(SystemExit) as stop:
            self.publish("--chapters", "1-2")
        self.assertIn("No mp4 for chapter(s) 2", str(stop.exception))

    def test_render_only_and_dry_runs(self):
        mp4_path(self.slug, 3).unlink()
        self.assertIn("Make chapter(s) 3", self.publish("--chapters", "1-3", "--dry-run", "--render-only"))
        self.assertIn("Upload 2 videos: 1-2, 3", self.publish("--chapters", "1-3", "--dry-run", "--group", "2"))
        self.assertIn("as one video", self.publish("--chapters", "3", "--dry-run"))
        self.publish("--chapters", "1-3", "--render-only")
        self.assertEqual((self.rendered, self.uploaded), ([[3]], []))
        mp4_path(self.slug, 3).write_bytes(b"x")
        self.assertIn("already have an mp4", self.publish("--chapters", "1-3", "--dry-run", "--render-only"))
        with patch.object(publish.upload, "run", lambda *a, **kw: self.uploaded.append("dry")):
            self.publish("--chapters", "1-3", "--dry-run")
        self.assertEqual(self.uploaded, ["dry"])

    def test_long_video_needs_a_verified_channel(self):
        self.yt.replies["channels.list"] = {"items": [{"status": {}}]}
        with self.assertRaises(SystemExit) as stop:
            self.publish("--chapters", "1-2")
        self.assertIn("phone-verified", str(stop.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
