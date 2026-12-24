#!/usr/bin/env python3
"""The six kinds, story planning, the old-queue migration and the jobs CLI.
No network, GPU or YouTube is used: those calls are replaced."""

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio import cli, migrate  # noqa: E402
from tellio.adapters import storage, youtube  # noqa: E402
from tellio.adapters.youtube import QuotaExceeded, UploadSession, UploadUncertain, prepare_resumable  # noqa: E402
from tellio.kernel.context import Context  # noqa: E402
from tellio.kernel.job import Cooldown, Done, Fatal, Retry  # noqa: E402
from tellio.kernel.registry import HANDLERS, load_kinds  # noqa: E402
from tellio.kernel.store import JobStore  # noqa: E402
from tellio.kinds.ytb_clip_upload import handler as upload_module  # noqa: E402
from tellio.kinds.ytb_metadata_upload import handler as metadata_module  # noqa: E402
from tellio.kinds.ytb_metadata_upload import studio as studio_module  # noqa: E402
from tellio.kinds.ytb_playback_check import handler as playback_module  # noqa: E402
from tellio.shared import upload as shared_upload  # noqa: E402
from tellio.kinds.ytb_clip_upload import plan  # noqa: E402
from tellio.shared.video import mp4_path, srt_path  # noqa: E402

KINDS = ["fetch_truyenfull", "fetch_youtube", "import_pdf", "whisper_subtitles", "audiobook_render",
         "ytb_clip_upload", "ytb_metadata_upload", "ytb_playback_check",
         "film_dubbing",
         "film_plan", "film_reference", "film_voice", "film_keyframe", "film_clip", "film_check", "film_merge", "film_upscale"]
load_kinds(KINDS)
CFG = {"privacy": "private"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for obj, name, value in ((storage, "ROOT", self.root), (youtube, "UPLOAD_LOCK", self.root / "upload.lock"),
                                 (upload_module, "youtube_config", lambda story: dict(CFG)),
                                 (plan, "youtube_config", lambda story: dict(CFG)),
                                 (metadata_module, "youtube_config", lambda story: dict(CFG)),
                                 (shared_upload, "mp4_seconds", lambda path: 100.0)):
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.store = JobStore(self.root / "jobs.sqlite3")
        self.addCleanup(self.store.close)

    def handler(self, kind, **cfg):
        return HANDLERS[kind](cfg)

    def job(self, kind, payload, checkpoint=None, **kw):
        job_id, _ = self.store.add(kind, payload, checkpoint=checkpoint, **kw)
        self.store.claim(job_id)
        job = self.store.get(job_id)
        return job, Context(self.store, job)

    def make_story(self, story, chapters, rendered=()):
        directory = storage.story_dir(story)
        directory.mkdir(parents=True)
        storage.save_json(directory / "book.json", {"title": story, "chapters": chapters})
        for n in rendered:
            mp4_path(story, n).parent.mkdir(parents=True, exist_ok=True)
            mp4_path(story, n).write_bytes(b"video")
            srt_path(story, n).write_text("subtitle", encoding="utf-8")

    def book(self, story):
        return {c["n"]: c for c in storage.load_json(storage.story_dir(story) / "book.json")["chapters"]}


def finished(chapter_ids, video="vid"):
    return [{"n": n, "youtube_id": video, "youtube_captions": True, "youtube_thumbnail": True} for n in chapter_ids]


class YouTubePlaybackTests(Base):
    def test_two_minute_samples_and_ten_reproducible_random_seeks(self):
        with patch.object(playback_module, "sync_playwright") as playwright, patch.object(playback_module, "watch") as watch:
            browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value.__enter__.return_value
            page = browser.new_page.return_value
            page.evaluate.side_effect = lambda script: 300 if script == "player.getDuration()" else {
                "time": 0, "state": 1, "error": None}
            watch.return_value = 0
            _, ctx = self.job("ytb_playback_check", {})
            playback_module.check_playback("abcdefghijk", ctx)
            first = watch.call_args_list
            watch.reset_mock()
            playback_module.check_playback("abcdefghijk", ctx)
            self.assertEqual(first, watch.call_args_list)
        self.assertEqual([item.args[1] for item in first], [120, *([6] * 10), 120])
        self.assertEqual(first[-1].kwargs["seek"], 60)
        seeks = [item.kwargs["seek"] for item in first[1:-1]]
        self.assertEqual(sorted(int(position / 29.2) for position in seeks), list(range(10)))
        self.assertNotEqual(seeks, sorted(seeks))

    def test_startup_mode_checks_only_the_opening(self):
        with patch.object(playback_module, "sync_playwright") as playwright, patch.object(playback_module, "watch") as watch:
            browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value.__enter__.return_value
            page = browser.new_page.return_value
            page.evaluate.side_effect = lambda script: 300 if script == "player.getDuration()" else {
                "time": 0, "state": 1, "error": None}
            watch.return_value = 0
            job, ctx = self.job("ytb_playback_check", {"youtube_id": "abcdefghijk", "mode": "startup"})
            self.assertIsInstance(self.handler("ytb_playback_check").run(job, ctx), Done)
            watch.assert_called_once_with(page, 15)
            self.assertEqual(self.store.get(job.id).checkpoint["stage"], "startup check passed")

    def test_checks_published_video_without_an_upload_job(self):
        job, ctx = self.job("ytb_playback_check", {"youtube_id": "abcdefghijk"})
        with patch.object(playback_module, "check_playback") as check:
            outcome = self.handler("ytb_playback_check").run(job, ctx)
        self.assertIsInstance(outcome, Done)
        check.assert_called_once_with("abcdefghijk", ctx, mode="full")
        self.assertEqual(self.store.get(job.id).checkpoint["youtube_id"], "abcdefghijk")
        self.assertEqual(self.store.get(job.id).depends_on, [])

    def test_uses_saved_video_on_legacy_retry_and_records_playback_failure(self):
        job, ctx = self.job("ytb_playback_check", {})
        handler = self.handler("ytb_playback_check")
        self.assertIsInstance(handler.run(job, ctx), Fatal)
        job, ctx = self.job("ytb_playback_check", {}, checkpoint={"youtube_id": "abcdefghijk"})
        with patch.object(playback_module, "check_playback", side_effect=ValueError("Player stopped")) as check:
            outcome = handler.run(job, ctx)
        check.assert_called_once_with("abcdefghijk", ctx, mode="full")
        self.assertEqual(outcome, Fatal("YouTube playback check failed: Player stopped"))


class FakeYouTube:
    """Stands in for uploader.upload_video: records calls, can fail at a step."""

    def __init__(self, fail_at=None, error=None, video="new-video"):
        self.fail_at, self.error, self.video, self.calls = fail_at, error, video, []

    def __call__(self, yt, story, book, chapters, starts, cfg, privacy, session=None, strict_metadata=False, with_metadata=True):
        assert not with_metadata, "a clip job leaves thumbnail and subtitles to Studio"
        self.calls.append(SimpleNamespace(story=story, chapters=[c["n"] for c in chapters], starts=starts,
                                          resume_uri=session.uri))
        if self.fail_at == "before_id":
            session.remember("https://upload.example/session-secret", 5, 7)
            raise self.error
        if not any(c.get("youtube_id") for c in chapters):
            session.remember("https://upload.example/session-secret", 5, 7)
            session.completed(self.video)
            for c in chapters:
                c["youtube_id"] = self.video
        if self.fail_at == "after_id":
            raise self.error
        storage.save_chapters(story, chapters)


def quota():
    error = QuotaExceeded()
    error.__cause__ = RuntimeError("quotaExceeded https://upload.example/session-secret")
    return error


class YoutubeUploadTests(Base):
    def run_upload(self, fake, payload=None, checkpoint=None, client=None, **cfg):
        job, ctx = self.job("ytb_clip_upload", payload or {"story": "s", "chapters": [1, 2]}, checkpoint)
        h = self.handler("ytb_clip_upload", retry_after_min=120, cooldown_after_quota_h=2, **cfg)
        calls = []
        with patch.object(upload_module.uploader, "upload_video", fake):
            outcome = h.run(job, ctx, client=client or (lambda **kw: calls.append(kw) or "yt"))
        return outcome, self.store.get(job.id), calls

    def test_fresh_upload_checkpoints_each_step(self):
        self.make_story("s", [{"n": 1}, {"n": 2}], rendered=(1, 2))
        fake = FakeYouTube()
        outcome, job, calls = self.run_upload(fake)
        self.assertEqual(outcome, Done())
        self.assertEqual(job.checkpoint, {"youtube_id": "new-video", "duration": 200.0})
        self.assertEqual(fake.calls[0].starts, [0.0, 100.0])
        self.assertEqual(calls, [{"interactive": False}])

    def test_quota_cools_down_and_hides_session(self):
        self.make_story("s", [{"n": 1}, {"n": 2}], rendered=(1, 2))
        before = time.time()
        outcome, job, _ = self.run_upload(FakeYouTube("after_id", quota()))
        self.assertIsInstance(outcome, Cooldown)
        self.assertAlmostEqual(outcome.after - before, 7200, delta=5)
        self.assertEqual(job.checkpoint["youtube_id"], "new-video", "the video id survives the quota stop")

    def test_rerun_after_quota_is_done_once_the_video_exists(self):
        # quan-lo-thuong-do #55: the video was up, but the API playlist add kept hitting the quota and held
        # back its Studio job. The playlist is the Studio job's now: a video on YouTube is all this job needs.
        self.make_story("s", [{"n": 1}, {"n": 2}], rendered=(1, 2))
        with patch.object(upload_module, "youtube_config", lambda story: dict(CFG, playlist_id="PL")):
            self.run_upload(FakeYouTube("after_id", quota()))
            job_id = max(self.store.all())
            self.store.finish(job_id, Cooldown(0, "q"))
            self.store.claim(job_id)
            job = self.store.get(job_id)
            fake = FakeYouTube()
            with patch.object(upload_module.uploader, "upload_video", fake):
                outcome = self.handler("ytb_clip_upload").run(job, Context(self.store, job), client=lambda **kw: 1 / 0)
        self.assertEqual(outcome, Done())
        self.assertEqual(fake.calls, [], "no API call at all")
        self.assertNotIn("youtube_playlist_ids", self.book("s")[1])

    def test_session_is_resumed_and_redacted_in_errors(self):
        self.make_story("s", [{"n": 1}], rendered=(1,))
        before = time.time()
        outcome, job, _ = self.run_upload(FakeYouTube("before_id", RuntimeError("reset at https://upload.example/session-secret")),
                                          {"story": "s", "chapters": [1]})
        self.assertIsInstance(outcome, Retry)
        self.assertAlmostEqual(outcome.after - before, 120 * 60, delta=5)
        self.assertNotIn("session-secret", outcome.reason)
        self.assertEqual(job.checkpoint["upload_uri"], "https://upload.example/session-secret")
        fake = FakeYouTube()
        self.run_upload(fake, {"story": "s", "chapters": [1]}, checkpoint=job.checkpoint)
        self.assertEqual(fake.calls[0].resume_uri, "https://upload.example/session-secret")

    def test_uncertain_upload_is_fatal(self):
        self.make_story("s", [{"n": 1}], rendered=(1,))
        outcome, _, _ = self.run_upload(FakeYouTube("before_id", UploadUncertain("session expired")),
                                        {"story": "s", "chapters": [1]})
        self.assertIsInstance(outcome, Fatal)
        self.assertIn("jobs resolve", outcome.reason)

    def test_missing_render_without_video_is_fatal(self):
        self.make_story("s", [{"n": 1}, {"n": 2}], rendered=(1,))
        fake = FakeYouTube()
        outcome, _, calls = self.run_upload(fake)
        self.assertIsInstance(outcome, Fatal)
        self.assertIn("audiobook_render", outcome.reason)
        self.assertEqual((fake.calls, calls), ([], []))

    def test_missing_render_with_open_session_is_fatal_uncertain(self):
        self.make_story("s", [{"n": 1}], rendered=())
        outcome, _, _ = self.run_upload(FakeYouTube(), {"story": "s", "chapters": [1]},
                                        checkpoint={"upload_uri": "https://upload.example/x", "upload_size": 1, "upload_mtime_ns": 1})
        self.assertIsInstance(outcome, Fatal)
        self.assertIn("resumable", outcome.reason)

    def test_a_video_already_up_is_done_without_youtube(self):
        self.make_story("s", [{"n": 1, "youtube_id": "vid"}, {"n": 2, "youtube_id": "vid"}])
        outcome, _, calls = self.run_upload(FakeYouTube(), client=lambda **kw: self.fail("called YouTube"))
        self.assertEqual(outcome, Done())
        self.assertNotIn("status", self.book("s")[1], "uploaded only once Studio added the rest")

    def test_saved_video_id_reaches_book_after_crash(self):
        self.make_story("s", [{"n": 1}], rendered=(1,))
        fake = FakeYouTube()
        outcome, _, _ = self.run_upload(fake, {"story": "s", "chapters": [1]}, checkpoint={"youtube_id": "known"})
        self.assertEqual(outcome, Done())
        self.assertEqual(self.book("s")[1]["youtube_id"], "known")
        self.assertEqual(fake.calls, [], "nothing left for the API: Studio adds the rest")

    def test_mixed_videos_are_fatal(self):
        self.make_story("s", [{"n": 1, "youtube_id": "a"}, {"n": 2, "youtube_id": "b"}])
        outcome, _, _ = self.run_upload(FakeYouTube())
        self.assertIsInstance(outcome, Fatal)
        self.make_story("t", [{"n": 1, "youtube_id": "a"}, {"n": 2}], rendered=(1, 2))
        outcome, _, _ = self.run_upload(FakeYouTube(), {"story": "t", "chapters": [1, 2]})
        self.assertIsInstance(outcome, Fatal)

    def test_shared_upload_lock(self):
        self.make_story("s", [{"n": 1}], rendered=(1,))
        with youtube.upload_lock() as held:      # a manual `tellio upload` is running
            self.assertTrue(held)
            outcome, _, _ = self.run_upload(FakeYouTube(), {"story": "s", "chapters": [1]})
            with youtube.upload_lock() as second:
                self.assertFalse(second)
        self.assertIsInstance(outcome, Retry)
        self.assertIn("another upload", outcome.reason)

    def test_bad_payload(self):
        outcome, _, _ = self.run_upload(FakeYouTube(), {"story": "s"})
        self.assertIsInstance(outcome, Fatal)

    def test_long_video_needs_permission(self):
        self.make_story("s", [{"n": 1}], rendered=(1,))
        with patch.object(shared_upload, "mp4_seconds", lambda p: 10 ** 6), \
                patch.object(youtube, "long_uploads_allowed", lambda yt: False):
            outcome, _, _ = self.run_upload(FakeYouTube(), {"story": "s", "chapters": [1]})
        self.assertIsInstance(outcome, Retry)
        self.assertIn("long uploads", outcome.reason)


class ResumableTests(Base):
    def test_resumable_upload_checkpoints_before_media_transfer(self):
        video = self.root / "video.mp4"
        video.write_bytes(b"0123456789")
        remembered = []

        class Response(dict):
            def __init__(self, status, **headers):
                super().__init__(headers)
                self.status = status

        def make_request(response, body=b""):
            return SimpleNamespace(
                http=SimpleNamespace(request=lambda *args, **kw: (response, body)),
                headers={}, body_size=2, body="{}", uri="init", method="POST",
                resumable=SimpleNamespace(mimetype=lambda: "video/mp4"),
                resumable_uri=None, resumable_progress=0)

        req = make_request(Response(200, location="private-session"))
        session = UploadSession(None, None, None, lambda *args: remembered.append(args), lambda _: None)
        self.assertIsNone(prepare_resumable(req, video, session))
        self.assertEqual(remembered[0][0:2], ("private-session", 10))

        session = UploadSession("private-session", 10, video.stat().st_mtime_ns, lambda *_: None, lambda _: None)
        req = make_request(Response(308, range="bytes=0-4"))
        self.assertIsNone(prepare_resumable(req, video, session))
        self.assertEqual(req.resumable_progress, 5)
        req = make_request(Response(201), json.dumps({"id": "video123"}).encode())
        self.assertEqual(prepare_resumable(req, video, session), {"id": "video123"})
        with self.assertRaises(UploadUncertain):
            prepare_resumable(make_request(Response(404)), video, session)


class AudiobookRenderTests(Base):
    def test_renders_only_when_files_missing(self):
        self.make_story("s", [{"n": 1}, {"n": 2}], rendered=(1, 2))
        job, ctx = self.job("audiobook_render", {"story": "s", "chapters": [1, 2]})
        h = self.handler("audiobook_render")
        self.assertEqual(h.run(job, ctx, render=lambda *a: self.fail("rendered again")), Done())

    def test_render_then_check(self):
        self.make_story("s", [{"n": 1}])
        job, ctx = self.job("audiobook_render", {"story": "s", "chapters": [1]})
        h = self.handler("audiobook_render")
        with self.assertRaisesRegex(RuntimeError, "missing after rendering"):
            h.run(job, ctx, render=lambda story, chapters: None)
        made = []

        def render(story, chapters):
            made.append(chapters)
            mp4_path(story, 1).parent.mkdir(parents=True, exist_ok=True)
            mp4_path(story, 1).write_bytes(b"v")
            srt_path(story, 1).write_text("s")
        self.assertEqual(h.run(job, ctx, render=render), Done())
        self.assertEqual(made, [[1]])

    def test_can_start_waits_for_orphan_gpu_lock(self):
        job, _ = self.job("audiobook_render", {"story": "s", "chapters": [1]})
        h = self.handler("audiobook_render")
        with patch("tellio.adapters.gpu.task_idle", lambda story, chapters: False):
            self.assertIn("GPU lock", h.can_start(job))
        with patch("tellio.adapters.gpu.task_idle", lambda story, chapters: True):
            self.assertIsNone(h.can_start(job))

    def test_bad_payload(self):
        job, ctx = self.job("audiobook_render", {"story": "s"})
        self.assertIsInstance(self.handler("audiobook_render").run(job, ctx), Fatal)


class CommandKindTests(Base):
    def runner(self):
        calls = []
        return calls, lambda module, args, env=None: calls.append((module, args, env))

    def test_fetch_truyenfull(self):
        calls, runner = self.runner()
        job, ctx = self.job("fetch_truyenfull", {"url": "u", "slug": "s", "all": True, "max": 5, "refetch": False})
        self.assertEqual(self.handler("fetch_truyenfull").run(job, ctx, runner=runner), Done())
        self.assertEqual(calls, [("tellio.kinds.fetch_truyenfull.truyenfull", ["u", "s", "--all", "--max", "5"], None)])
        job, ctx = self.job("fetch_truyenfull", {"url": "u"})
        self.assertIsInstance(self.handler("fetch_truyenfull").run(job, ctx, runner=runner), Fatal)

    def test_import_pdf(self):
        calls, runner = self.runner()
        job, ctx = self.job("import_pdf", {"pdf": "book.pdf", "slug": "b", "title": "B", "deep_work_layout": True})
        self.assertEqual(self.handler("import_pdf").run(job, ctx, runner=runner), Done())
        self.assertEqual(calls, [("tellio.kinds.import_pdf.pdf",
                                  ["book.pdf", "--slug", "b", "--title", "B", "--deep-work-layout"], None)])
        job, ctx = self.job("import_pdf", {"pdf": "book.pdf"})
        self.assertIsInstance(self.handler("import_pdf").run(job, ctx, runner=runner), Fatal)

    def test_fetch_youtube(self):
        calls, runner = self.runner()
        h = self.handler("fetch_youtube")
        job, ctx = self.job("fetch_youtube", {"playlist": "p", "slug": "s", "reverse": True})
        h.run(job, ctx, runner=runner)
        job, ctx = self.job("fetch_youtube", {"video": "v", "title": "T"})
        h.run(job, ctx, runner=runner)
        self.assertEqual(calls, [("tellio.kinds.fetch_youtube.playlist", ["p", "--slug", "s", "--reverse"], None),
                                 ("tellio.kinds.fetch_youtube.video", ["v", "--title", "T"], None)])
        for payload in ({}, {"playlist": "p", "video": "v"}):
            job, ctx = self.job("fetch_youtube", payload)
            self.assertIsInstance(h.run(job, ctx, runner=runner), Fatal)

    def test_film_dubbing_holds_its_gpu_lock(self):
        calls, runner = self.runner()
        job, ctx = self.job("film_dubbing", {"film": "Heat", "audio": 2})
        h = self.handler("film_dubbing")
        self.assertEqual(h.run(job, ctx, runner=runner), Done())
        self.assertEqual(calls, [("tellio.kinds.film_dubbing.pipeline", ["Heat", "--audio", "2"],
                                  {"TELLIO_GPU_LOCK": f"/tmp/tellio-film_dubbing-{job.id}.lock"})])
        with patch("tellio.adapters.gpu.lock_free", lambda lock: False):
            self.assertIn("GPU lock", h.can_start(job))
        job, ctx = self.job("film_dubbing", {})
        self.assertIsInstance(h.run(job, ctx, runner=runner), Fatal)

    def test_whisper_halves_batch_on_out_of_memory(self):
        codes, calls = [3, 3, 0], []

        def remote(module, args, lock, python=None, path=None, check=True):
            calls.append((args[-1], lock, python, path, check))
            return codes.pop(0)
        job, ctx = self.job("whisper_subtitles", {"slug": "s", "url": "u", "videos": "5,9"})
        h = self.handler("whisper_subtitles", batch=8, python="~/w/python", path="~/w")
        self.assertEqual(h.run(job, ctx, remote=remote), Done())
        lock = f"/tmp/tellio-whisper_subtitles-{job.id}.lock"
        self.assertEqual(calls, [(8, lock, "~/w/python", "~/w", False), (4, lock, "~/w/python", "~/w", False),
                                 (2, lock, "~/w/python", "~/w", False)])
        self.assertEqual(self.store.get(job.id).checkpoint, {"batch": 2})

    def test_whisper_gives_up(self):
        job, ctx = self.job("whisper_subtitles", {"slug": "s", "url": "u"}, checkpoint={"batch": 1})
        h = self.handler("whisper_subtitles")
        with self.assertRaisesRegex(RuntimeError, "exited with 3"):
            h.run(job, ctx, remote=lambda *a, **k: 3)
        with self.assertRaisesRegex(RuntimeError, "exited with 1"):
            h.run(job, ctx, remote=lambda *a, **k: 1)
        job, ctx = self.job("whisper_subtitles", {"slug": "s"})
        self.assertIsInstance(h.run(job, ctx), Fatal)


class FakeStudio:
    """Stands in for adapters.studio_browser.connection: records what Studio was asked to do."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    @contextlib.contextmanager
    def __call__(self, url=None):
        yield self

    def playlist_title(self, playlist_id):
        return {"PL": "Story playlist", "BOOKS": "Books"}[playlist_id]

    def details(self, video_id, thumbnail=None, playlist=None, remove_playlist=None):
        self.calls.append(("details", video_id, bool(thumbnail), playlist) + ((remove_playlist,) if remove_playlist else ()))

    def subtitles(self, video_id, srt):
        if self.fail:
            raise self.fail
        self.calls.append(("subtitles", video_id, Path(srt).read_text(encoding="utf-8")))


class MetadataUploadTests(Base):
    def run_metadata(self, studio, clip_checkpoint, payload=None):
        payload = payload or {"story": "s", "chapters": [1, 2]}
        clip, _ = self.store.add("ytb_clip_upload", payload, status="done", checkpoint=clip_checkpoint)
        job, ctx = self.job("ytb_metadata_upload", payload, depends_on=[clip])
        with patch.object(studio_module.studio_browser, "connection", studio), \
                patch.object(studio_module, "find_cover", lambda story: self.root / "cover.jpg"):
            return self.handler("ytb_metadata_upload", retry_after_min=30).run(job, ctx), self.store.get(job.id)

    def test_audiobook_group_gets_thumbnail_and_joined_subtitles_in_studio(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v", "youtube_start": 0.0},
                              {"n": 2, "youtube_id": "v", "youtube_start": 100.0}], rendered=(1, 2))
        for n in (1, 2):
            srt_path("s", n).write_text(f"1\n00:00:01,000 --> 00:00:02,000\nchapter {n}\n", encoding="utf-8")
        studio = FakeStudio()
        outcome, _ = self.run_metadata(studio, {"youtube_id": "v"})
        self.assertEqual(outcome, Done())
        self.assertEqual(studio.calls[0], ("details", "v", True, None))
        self.assertIn("00:01:41,000 --> 00:01:42,000\nchapter 2", studio.calls[1][2], "shifted to the second chapter")
        book = self.book("s")
        self.assertTrue(all(book[n]["youtube_thumbnail"] and book[n]["youtube_captions"] for n in (1, 2)))
        self.assertEqual(book[1]["status"], "uploaded")
        self.assertEqual(list((storage.story_dir("s") / "groups").glob("*.srt")), [], "the joined subtitles go")

    def test_audiobook_playlist_is_ticked_in_studio(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v"}], rendered=(1,))
        studio = FakeStudio()
        with patch.object(metadata_module, "youtube_config", lambda story: dict(CFG, playlist_id="PL")):
            outcome, _ = self.run_metadata(studio, {"youtube_id": "v"}, {"story": "s", "chapters": [1]})
        self.assertEqual(outcome, Done())
        self.assertEqual(studio.calls[0], ("details", "v", True, "Story playlist"))
        chapter = self.book("s")[1]
        self.assertEqual((chapter["youtube_playlist_ids"], chapter["youtube_playlist"]), (["PL"], True))
        again = FakeStudio()   # a rerun neither ticks it again nor resets the thumbnail
        with patch.object(metadata_module, "youtube_config", lambda story: dict(CFG, playlist_id="PL")):
            self.run_metadata(again, {"youtube_id": "v"}, {"story": "s", "chapters": [1]})
        self.assertEqual([c[0] for c in again.calls], [])

    def test_audiobook_moves_from_the_books_playlist_in_studio(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v", "youtube_thumbnail": True,
                               "youtube_playlist_ids": ["BOOKS"]}], rendered=(1,))
        studio = FakeStudio()
        cfg = dict(CFG, playlist_id="PL", books_playlist_id="BOOKS")
        with patch.object(metadata_module, "youtube_config", lambda story: cfg):
            outcome, _ = self.run_metadata(studio, {"youtube_id": "v"}, {"story": "s", "chapters": [1]})
        self.assertEqual(outcome, Done())
        self.assertEqual(studio.calls[0], ("details", "v", False, "Story playlist", "Books"))
        self.assertEqual(self.book("s")[1]["youtube_playlist_ids"], ["PL"])

    def test_studio_trouble_retries_and_keeps_what_was_done(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v"}], rendered=(1,))
        outcome, _ = self.run_metadata(FakeStudio(fail=RuntimeError("Sign in to YouTube Studio")),
                                       {"youtube_id": "v"}, {"story": "s", "chapters": [1]})
        self.assertIsInstance(outcome, Retry)
        self.assertIn("Sign in", outcome.reason)
        self.assertTrue(self.book("s")[1]["youtube_thumbnail"])
        self.assertNotIn("youtube_captions", self.book("s")[1])

    def test_waits_while_youtube_processes_a_new_video(self):
        clip, _ = self.store.add("ytb_clip_upload", {"story": "s", "chapters": [1]}, status="done",
                                 checkpoint={"youtube_id": "v"})
        job, ctx = self.job("ytb_metadata_upload", {"story": "s", "chapters": [1]}, depends_on=[clip])
        studio = FakeStudio()
        with patch.object(studio_module.studio_browser, "connection", studio):
            outcome = self.handler("ytb_metadata_upload", processing_wait_min=10).run(job, ctx)
        self.assertIsInstance(outcome, Retry)
        self.assertAlmostEqual(outcome.after, self.store.get(clip).updated_at + 600, delta=1)
        self.assertEqual(studio.calls, [], "Studio is not opened before the wait is over")

    def test_fifth_failure_leaves_the_job_failed(self):
        clip, _ = self.store.add("ytb_clip_upload", {"story": "s", "chapters": [1]}, status="done",
                                 checkpoint={"youtube_id": "v"})
        job, ctx = self.job("ytb_metadata_upload", {"story": "s", "chapters": [1]}, depends_on=[clip])
        handler = self.handler("ytb_metadata_upload", retry_after_min=5, max_failures=5)
        with patch.object(handler, "_audiobook", side_effect=RuntimeError("no control")):
            outcomes = [handler.run(job, ctx) for _ in range(5)]
        self.assertTrue(all(isinstance(o, Retry) for o in outcomes[:4]))
        self.assertEqual(outcomes[4], Fatal("failed 5 times: no control"))
        self.assertNotIn("failures", self.store.get(job.id).checkpoint, "a person's retry starts over")

    def test_needs_its_clip_job(self):
        job, ctx = self.job("ytb_metadata_upload", {"story": "s", "chapters": [1]})
        self.assertIsInstance(self.handler("ytb_metadata_upload").run(job, ctx), Fatal)
        self.make_story("s", [{"n": 1}], rendered=(1,))
        outcome, _ = self.run_metadata(FakeStudio(), {}, {"story": "s", "chapters": [1]})
        self.assertIsInstance(outcome, Fatal)

    def test_split_turns_each_upload_into_two_jobs(self):
        done, _ = self.store.add("youtube_upload", {"story": "s", "chapters": [1]}, key="youtube_upload:s:1-1",
                                 status="done", checkpoint={"youtube_id": "a"})
        film = {"film": True, "story": "f", "episode": "0001", "version": "v001", "playlist_id": "PL"}
        waiting, _ = self.store.add("youtube_upload", film, key="youtube_upload:f:0001:v001", depends_on=[done],
                                    last_error="cooldown: quota", run_after=50,
                                    checkpoint={"youtube_id": "b", "youtube_thumbnail": True, "captions_sent": True})
        counts = migrate.split_uploads(self.store)
        self.assertEqual(counts, {("ytb_clip_upload", "done"): 1, ("ytb_clip_upload", "pending"): 1,
                                  ("ytb_metadata_upload", "done"): 1, ("ytb_metadata_upload", "pending"): 1})
        jobs = self.store.all()
        clip = jobs[waiting]
        meta = next(j for j in jobs.values() if j.kind == "ytb_metadata_upload" and j.depends_on == [waiting])
        self.assertEqual((clip.kind, clip.key, clip.depends_on, clip.checkpoint),
                         ("ytb_clip_upload", "ytb_clip_upload:f:0001:v001", [done], {"youtube_id": "b"}))
        self.assertEqual((meta.key, meta.status, meta.checkpoint),
                         ("ytb_metadata_upload:f:0001:v001", "pending", {"youtube_thumbnail": True}))
        self.assertEqual(self.store.cooldown_until("ytb_clip_upload"), 50, "a spent quota still pauses uploads")
        self.assertEqual(migrate.split_uploads(self.store), {}, "running it twice does nothing")


class PlanTests(Base):
    def test_groups_states_and_chain(self):
        self.make_story("s", finished([1]) + [{"n": 2}, {"n": 3}, {"n": 4}, {"n": 5}], rendered=(2, 3))
        groups = plan.plan_story("s", 2)
        self.assertEqual([(g.chapters, g.state) for g in groups],
                         [((1,), "uploaded"), ((2, 3), "rendered"), ((4, 5), "render")])
        added = plan.add_groups(self.store, groups)
        jobs = self.store.all()
        self.assertEqual([(jobs[i].kind, jobs[i].status, jobs[i].depends_on) for i in added], [
            ("ytb_clip_upload", "done", []),
            ("ytb_metadata_upload", "done", [added[0]]),
            ("ytb_clip_upload", "pending", [added[0]]),
            ("ytb_metadata_upload", "pending", [added[2]]),
            ("audiobook_render", "pending", []),
            ("ytb_clip_upload", "pending", [added[2], added[4]]),
            ("ytb_metadata_upload", "pending", [added[5]]),
        ])
        again = plan.plan_story("s", 2, taken=plan.taken_chapters(self.store, "s"))
        self.assertEqual(again, [])
        self.assertEqual(plan.add_groups(self.store, groups), [], "the same groups are not added twice")

    def test_existing_video_with_missing_metadata(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v"}, {"n": 2, "youtube_id": "v"}])
        groups = plan.plan_story("s", 5)
        self.assertEqual([(g.chapters, g.state, g.youtube_id) for g in groups], [((1, 2), "video", "v")])
        clip, metadata = (self.store.get(i) for i in plan.add_groups(self.store, groups))
        self.assertEqual((clip.status, clip.checkpoint), ("done", {"youtube_id": "v"}), "up and in its playlists")
        self.assertEqual((metadata.kind, metadata.status, metadata.depends_on), ("ytb_metadata_upload", "pending", [clip.id]))

    def test_partial_video_selection_is_refused(self):
        self.make_story("s", [{"n": 1, "youtube_id": "v"}, {"n": 2, "youtube_id": "v"}, {"n": 3}])
        with self.assertRaisesRegex(ValueError, "only part"):
            plan.plan_story("s", 5, numbers=[2, 3])
        with self.assertRaisesRegex(ValueError, "missing"):
            plan.plan_story("s", 5, numbers=[9])
        with self.assertRaises(ValueError):
            plan.plan_story("s", 0)

    def test_new_groups_wait_for_earlier_uploads(self):
        self.make_story("s", [{"n": n} for n in range(1, 5)], rendered=range(1, 5))
        first = plan.add_groups(self.store, plan.plan_story("s", 2, numbers=[1, 2]))
        later = plan.add_groups(self.store, plan.plan_story("s", 2, taken=plan.taken_chapters(self.store, "s")))
        self.assertEqual(self.store.get(later[0]).depends_on, first[:1], "the video waits for the previous video only")


class GpuAdapterTests(Base):
    """The GPU commands run here when gpu.json names no host: real shell, real flock."""

    def setUp(self):
        super().setUp()
        p = patch("tellio.adapters.gpu.load_config", lambda name: {})
        p.start()
        self.addCleanup(p.stop)

    def test_run_python_and_module_hold_their_lock(self):
        from tellio.adapters import gpu
        from tellio.kernel.locks import try_lock
        out, lock = self.root / "out.txt", str(self.root / "gpu.lock")
        gpu.run_python("import sys; open(sys.argv[1], 'w').write('voiced')", [out], lock=lock)
        self.assertEqual(out.read_text(), "voiced")
        self.assertTrue(gpu.lock_free(lock))
        self.assertEqual(gpu.run_module("platform", [], lock, check=False), 0)
        held = try_lock(lock)                            # an orphan run still holds it
        try:
            self.assertFalse(gpu.lock_free(lock))
            self.assertNotEqual(gpu.run_module("platform", [], lock, check=False), 0, "a second run must not start")
            import subprocess
            with self.assertRaises(subprocess.CalledProcessError):
                gpu.run_python("pass", [], lock=lock)
        finally:
            import os
            os.close(held)


OLD_SCHEMA = """CREATE TABLE tasks (id INTEGER PRIMARY KEY, story TEXT, chapters TEXT, status TEXT, priority INTEGER,
retry_count INTEGER, next_retry_at INTEGER, youtube_id TEXT, duration_seconds REAL, last_error TEXT,
created_at INTEGER, updated_at INTEGER, upload_uri TEXT, upload_size INTEGER, upload_mtime_ns INTEGER)"""


class MigrateTests(Base):
    def old_db(self, rows):
        path = self.root / "tasks.sqlite3"
        db = sqlite3.connect(path)
        db.execute(OLD_SCHEMA)
        for i, (story, chapters, status, extra) in enumerate(rows, 1):
            row = dict(id=i, story=story, chapters=json.dumps(chapters), status=status, priority=0, retry_count=0,
                       next_retry_at=None, youtube_id=None, duration_seconds=None, last_error=None,
                       created_at=0, updated_at=0, upload_uri=None, upload_size=None, upload_mtime_ns=None) | extra
            db.execute(f"INSERT INTO tasks ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        db.commit()
        db.close()
        return path

    def test_mapping(self):
        path = self.old_db([
            ("b", [3], "RENDERED", {"priority": 4, "duration_seconds": 9.5}),
            ("a", [1, 2], "UPLOADED", {"youtube_id": "v1"}),
            ("a", [3], "METADATA_FAILED", {"youtube_id": "v2", "next_retry_at": 5000, "retry_count": 2,
                                           "last_error": "HttpError 403 quotaExceeded"}),
            ("a", [4], "RENDERED", {}),
            ("a", [5], "RENDER_FAILED", {"next_retry_at": 6000, "last_error": "ssh"}),
            ("a", [6], "UPLOAD_REVIEW", {"upload_uri": "s", "upload_size": 1, "upload_mtime_ns": 2}),
            ("b", [1, 2], "UPLOAD_FAILED", {"next_retry_at": 7000, "last_error": "timeout"}),
        ])
        counts = migrate.migrate(migrate.read_tasks(path), self.store)
        self.assertEqual(counts, {("ytb_clip_upload", "done"): 1, ("ytb_clip_upload", "pending"): 5,
                                  ("ytb_clip_upload", "failed"): 1, ("audiobook_render", "pending"): 1,
                                  ("ytb_metadata_upload", "done"): 1, ("ytb_metadata_upload", "pending"): 6})
        jobs = {(j.kind, j.payload["story"], j.payload["chapters"][0]): j for j in self.store.all().values()}

        def up(story, n):
            return jobs["ytb_clip_upload", story, n]

        self.assertEqual(up("a", 3).status, "pending")
        self.assertEqual((up("a", 3).run_after, up("a", 3).attempts), (5000, 2))
        self.assertTrue(up("a", 3).last_error.startswith("cooldown: "))
        self.assertEqual(up("a", 3).checkpoint, {"youtube_id": "v2"})
        self.assertEqual(up("a", 3).depends_on, [up("a", 1).id])
        self.assertEqual(up("a", 4).depends_on, [up("a", 3).id])
        render = jobs["audiobook_render", "a", 5]
        self.assertEqual((render.run_after, render.last_error), (6000, "retry: ssh"))
        self.assertEqual(up("a", 5).depends_on, [up("a", 4).id, render.id])
        self.assertEqual(up("a", 5).run_after, 0)
        self.assertEqual(up("a", 6).status, "failed")
        self.assertEqual(up("a", 6).checkpoint["upload_uri"], "s")
        self.assertEqual(up("b", 1).last_error, "retry: timeout")
        self.assertEqual(up("b", 3).priority, 4)
        self.assertEqual(up("b", 3).depends_on, [up("b", 1).id], "story order is by chapter, not old id")
        self.assertEqual(up("b", 3).checkpoint, {"duration": 9.5})
        self.assertEqual(self.store.cooldown_until("ytb_clip_upload"), 5000)
        before = len(self.store.all())
        migrate.migrate(migrate.read_tasks(path), self.store)
        self.assertEqual(len(self.store.all()), before, "running it twice adds nothing")

    def test_unknown_status_stops_everything(self):
        path = self.old_db([("a", [1], "RENDERED", {}), ("a", [2], "STRANGE", {})])
        with self.assertRaisesRegex(ValueError, "STRANGE"):
            migrate.migrate(migrate.read_tasks(path), self.store)
        self.assertEqual(self.store.all(), {})

    def test_old_file_is_not_written(self):
        path = self.old_db([("a", [1], "RENDERED", {})])
        before = path.read_bytes()
        migrate.migrate(migrate.read_tasks(path), self.store)
        self.assertEqual(path.read_bytes(), before)


class WakeGpuTests(unittest.TestCase):
    def run_cli(self, argv, up):
        from tellio.adapters import gpu
        answers, sent, out = iter(up), [], io.StringIO()
        ticks = iter(range(0, 10_000, 10))
        with patch.object(gpu, "available", lambda connect_timeout=15: next(answers)), \
                patch.object(gpu, "wake", sent.append), \
                patch("tellio.adapters.config.load_config", lambda name: {"mac": "aa:bb:cc:dd:ee:ff"}), \
                contextlib.redirect_stdout(out):
            cli.wake_gpu(argv, sleep=lambda s: None, clock=lambda: next(ticks))
        return sent, out.getvalue()

    def test_already_on_sends_nothing(self):
        self.assertEqual(self.run_cli([], [True]), ([], "GPU PC is already on\n"))

    def test_wakes_and_waits(self):
        sent, out = self.run_cli([], [False, False, True])
        self.assertEqual(sent, ["aa:bb:cc:dd:ee:ff"])
        self.assertIn("GPU PC is up after", out)

    def test_no_wait(self):
        sent, out = self.run_cli(["--no-wait"], [False])
        self.assertEqual((sent, out), (["aa:bb:cc:dd:ee:ff"], "wake signal sent to aa:bb:cc:dd:ee:ff\n"))

    def test_gives_up_after_timeout(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_cli(["--timeout", "30"], [False] * 10)
        self.assertIn("did not answer SSH within 30 s", str(stop.exception))

    def test_magic_packet(self):
        from tellio.adapters import gpu
        packets = []

        class FakeSocket:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def setsockopt(self, *a): pass
            def sendto(self, data, addr): packets.append((data, addr))

        with patch.object(gpu.socket, "socket", FakeSocket):
            gpu.wake("aa:bb:cc:dd:ee:ff")
        self.assertEqual(packets[0][0], b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16)
        self.assertEqual([addr for _, addr in packets], [("255.255.255.255", 9), ("192.168.31.255", 9)])


class CliTests(Base):
    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--database", str(self.root / "jobs.sqlite3"), *argv])
        return out.getvalue()

    def test_add_list_status_retry(self):
        self.assertIn("Added job 1", self.cli("jobs", "add", "film_dubbing", "--payload", '{"film": "Heat"}', "--priority", "2"))
        self.assertIn("Added job 2", self.cli("jobs", "add", "film_dubbing", "--payload", '{"film": "Ran"}', "--depends-on", "1"))
        self.assertEqual((self.store.get(1).priority, self.store.get(2).priority), (2, 0))
        self.assertIn("key k already", self.cli("jobs", "add", "x", "--payload", "{}", "--key", "k")
                      and self.cli("jobs", "add", "x", "--payload", "{}", "--key", "k"))
        listing = self.cli("jobs", "list", "--kind", "film_dubbing")
        self.assertIn("needs=1", listing)
        self.assertIn("film_dubbing", self.cli("jobs", "status"))
        self.store.claim(1)
        self.store.finish(1, Fatal("no subtitle"))
        self.assertIn("next tick", self.cli("jobs", "retry", "1"))
        self.assertEqual(self.store.get(1).status, "pending")

    def test_resolve(self):
        job_id, _ = self.store.add("ytb_clip_upload", {"story": "s", "chapters": [1]},
                                   checkpoint={"upload_uri": "u", "upload_size": 1, "upload_mtime_ns": 1, "duration": 3})
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.cli("jobs", "resolve", str(job_id), "--youtube-id", "v")   # not failed yet
        self.store.claim(job_id)
        self.store.finish(job_id, Fatal("uncertain"))
        self.cli("jobs", "resolve", str(job_id), "--youtube-id", "v")
        self.assertEqual(self.store.get(job_id).checkpoint, {"duration": 3, "youtube_id": "v"})
        self.store.claim(job_id)
        self.store.finish(job_id, Fatal("uncertain"))
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.cli("jobs", "resolve", str(job_id), "--retry-upload")       # a video is known
        self.store.save_checkpoint(job_id, {"upload_uri": "u"})
        self.cli("jobs", "resolve", str(job_id), "--retry-upload")
        self.assertEqual(self.store.get(job_id).checkpoint, {})

    def test_plan_dry_run_adds_nothing(self):
        self.make_story("s", [{"n": 1}, {"n": 2}])
        self.assertIn("render: 1", self.cli("jobs", "plan", "s", "--group", "2", "--dry-run"))
        self.assertEqual(self.store.all(), {})
        self.assertIn("Added 3 job(s)", self.cli("jobs", "plan", "s", "--group", "2"))

    def test_config_loads_every_kind(self):
        from tellio.kernel import config
        probes, kinds, shared_caps = config.load()
        self.assertEqual(sorted(kinds), sorted(KINDS))
        self.assertEqual(probes, ["gpu_ssh", "cpu", "disk:/mnt/ssd", "flow_browser"])
        self.assertEqual(kinds["ytb_clip_upload"]["retry_after_min"], 120)
        self.assertEqual(shared_caps, {"voice_render": 3, "flow_browser": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
