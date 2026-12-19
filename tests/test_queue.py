#!/usr/bin/env python3
"""Queue recovery and worker integration tests. No network or GPU is used."""

import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio.core import storage
from tellio.core.locking import worker_lock
from tellio.jobs import planning, render_worker, upload_worker
from tellio.jobs.models import PlannedTask, Status
from tellio.jobs.repository import Repository
from tellio.media.video import mp4_path, srt_path
from tellio.publishing.youtube_client import UploadSession, UploadUncertain, prepare_resumable, QuotaExceeded


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "state/tasks.sqlite3"
        self.cfg = {"privacy": "private", "playlist_id": "dedicated"}
        self.patch = patch.object(storage, "ROOT", self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.config_patch = patch.object(planning, "load_config", return_value=self.cfg)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.worker_cfg = {
            "render": {"enabled": True, "max_concurrent": 3,
                       "min_free_vram_gb": 4, "min_available_ram_gb": 4},
            "upload": {"enabled": True, "max_concurrent": 1},
        }
        for worker in (render_worker, upload_worker):
            worker_config = patch.object(worker, "load_config", return_value=self.worker_cfg)
            worker_config.start()
            self.addCleanup(worker_config.stop)

    def make_story(self, story, chapters, rendered=()):
        directory = storage.story_dir(story)
        directory.mkdir(parents=True)
        storage.save_json(directory / "book.json", {"title": story, "chapters": chapters})
        for chapter in chapters:
            folder = storage.chapter_dir(story, chapter["n"])
            folder.mkdir(parents=True)
            (folder / "raw.txt").write_text("text", encoding="utf-8")
        for n in rendered:
            mp4_path(story, n).parent.mkdir()
            mp4_path(story, n).write_bytes(b"video")
            srt_path(story, n).write_text("subtitle", encoding="utf-8")

    def test_exact_groups_and_history(self):
        self.make_story("test", [
            {"n": 1, "youtube_id": "existing", "youtube_captions": True,
             "youtube_thumbnail": True, "youtube_playlist_ids": ["dedicated"]},
            {"n": 2}, {"n": 4}, {"n": 5},
        ], rendered=(2, 4))
        groups = planning.plan_story("test", 2)
        self.assertEqual([(g.chapters, g.status) for g in groups], [
            ((1,), Status.UPLOADED), ((2, 4), Status.RENDERED), ((5,), Status.PENDING),
        ])
        with Repository(self.database) as repo:
            self.assertEqual(repo.enqueue(groups), 3)
            self.assertEqual(repo.enqueue(groups), 0)
            with self.assertRaisesRegex(ValueError, "overlap"):
                repo.enqueue([PlannedTask("test", (4, 5), Status.PENDING)])
            self.assertEqual(len(repo.tasks()), 3)

    def test_global_upload_retry_and_story_order(self):
        with Repository(self.database) as repo:
            repo.enqueue([
                PlannedTask("one", (1, 2), Status.RENDERED),
                PlannedTask("one", (3,), Status.RENDERED, 10),
                PlannedTask("two", (1,), Status.RENDERED),
                PlannedTask("render", (1,), Status.PENDING),
            ], now=100)
            first = repo.claim_upload(101)
            self.assertEqual(first.chapters, (1, 2))
            with Repository(self.database) as second_connection:
                self.assertIsNone(second_connection.claim_upload(101))
                render = second_connection.claim_render(101)
                self.assertEqual(render.story, "render")
                second_connection.fail(render.id, Status.RENDER_FAILED, "render failure", 1000, now=101)
            repo.fail(first.id, Status.UPLOAD_FAILED, "quota", 300, now=102)
            other = next(t for t in repo.tasks("two"))
            repo.fail(other.id, Status.METADATA_FAILED, "caption error", 350, now=102)
            self.assertIsNone(repo.claim_upload(349))
            retry = repo.claim_upload(350)
            self.assertEqual(retry.id, first.id)
            repo.video_uploaded(retry.id, "video")
            repo.uploaded(retry.id)
            self.assertIsNone(repo.get(retry.id).next_retry_at)
            self.assertEqual(repo.claim_upload(351).id, other.id)

    def test_crash_recovery_keeps_upload_session(self):
        with Repository(self.database) as repo:
            repo.enqueue([PlannedTask("one", (1,), Status.RENDERED)], now=100)
            task = repo.claim_upload(100)
            repo.remember_upload(task.id, "private-session", 1000, 123)
        with Repository(self.database) as repo:
            repo.recover("upload", 200)
            task = repo.claim_upload(200)
            self.assertEqual(task.upload_uri, "private-session")
            repo.video_uploaded(task.id, "id")
        with Repository(self.database) as repo:
            repo.recover("upload", 300)
            task = repo.claim_upload(300)
            self.assertEqual(task.status, Status.UPLOADING_METADATA)
            self.assertEqual(task.youtube_id, "id")
            self.assertIsNone(task.upload_uri)

    def test_metadata_retries_after_recording_video_id(self):
        self.make_story("story", [{"n": 1}, {"n": 2}], rendered=(1, 2))
        with Repository(self.database) as repo:
            repo.enqueue(planning.plan_story("story", 2))
        attempts = []

        def upload(_, story, book, chapters, starts, cfg, privacy, session, strict_metadata):
            if not chapters[0].get("youtube_id"):
                attempts.append("new")
                session.remember("private-url", 100, 1)
                session.completed("video123")
                # Simulate a crash/failure before book.json captured the ID.
                raise RuntimeError("metadata failed")
            attempts.append("metadata")
            for c in chapters:
                c.update(youtube_captions=True, youtube_thumbnail=True,
                         youtube_playlist_ids=["dedicated"], status="uploaded")
            storage.save_chapters(story, chapters)

        with patch.object(upload_worker.uploader, "upload_video", side_effect=upload), \
             patch.object(upload_worker, "mp4_seconds", return_value=1):
            upload_worker.run_once(self.database, client=lambda **kw: object())
            with Repository(self.database) as repo:
                task = repo.tasks()[0]
                self.assertEqual(task.status, Status.METADATA_FAILED)
                self.assertEqual(task.youtube_id, "video123")
                repo.retry(task.id)
            upload_worker.run_once(self.database, client=lambda **kw: object())
        with Repository(self.database) as repo:
            self.assertEqual(repo.tasks()[0].status, Status.UPLOADED)
        self.assertEqual(attempts, ["new", "metadata"])

    def test_renderer_skips_offline_and_resumes(self):
        self.make_story("story", [{"n": 1}, {"n": 2}], rendered=(1,))
        with Repository(self.database) as repo:
            repo.enqueue(planning.plan_story("story", 2))
        render_worker.run_once(self.database, resources=lambda: None)
        with Repository(self.database) as repo:
            self.assertEqual(repo.tasks()[0].status, Status.PENDING)

        def render(story, chapters):
            mp4_path(story, 2).parent.mkdir()
            mp4_path(story, 2).write_bytes(b"video")
            srt_path(story, 2).write_text("subtitle", encoding="utf-8")

        with patch.object(render_worker, "mp4_seconds", return_value=5):
            render_worker.run_once(self.database, renderer=render, resources=lambda: (8, 8))
        with Repository(self.database) as repo:
            self.assertEqual(repo.tasks()[0].status, Status.RENDERED)
            self.assertEqual(repo.tasks()[0].duration_seconds, 10)

    def test_three_render_workers_claim_distinct_tasks(self):
        self.make_story("story", [{"n": n} for n in range(1, 5)])
        with Repository(self.database) as repo:
            repo.enqueue(planning.plan_story("story", 1))
        started = [threading.Event() for _ in range(3)]
        release = threading.Event()

        def render(story, chapters):
            n = chapters[0]
            started[n - 1].set()
            if not release.wait(5):
                raise RuntimeError("Test worker timed out")
            mp4_path(story, n).parent.mkdir()
            mp4_path(story, n).write_bytes(b"video")
            srt_path(story, n).write_text("subtitle", encoding="utf-8")

        def work():
            render_worker.run_once(self.database, renderer=render, resources=lambda: (8, 8))

        with patch.object(render_worker, "mp4_seconds", return_value=5):
            threads = []
            try:
                for event in started:
                    thread = threading.Thread(target=work)
                    thread.start()
                    threads.append(thread)
                    self.assertTrue(event.wait(5))
                work()  # Fourth admission is rejected, without claiming another task.
                with Repository(self.database) as repo:
                    self.assertEqual([t.status for t in repo.tasks()], [Status.RENDERING] * 3 + [Status.PENDING])
            finally:
                release.set()
                for thread in threads:
                    thread.join(5)
        with Repository(self.database) as repo:
            self.assertEqual([t.status for t in repo.tasks()], [Status.RENDERED] * 3 + [Status.PENDING])

    def test_render_recovery_preserves_live_local_and_remote_tasks(self):
        self.make_story("story", [{"n": n} for n in range(1, 5)])
        with Repository(self.database) as repo:
            repo.enqueue(planning.plan_story("story", 1))
            tasks = [repo.claim_render(max_concurrent=3) for _ in range(3)]
        with worker_lock(self.database, f"render-task-{tasks[0].id}") as locked:
            self.assertTrue(locked)
            render_worker.run_once(self.database, resources=lambda: (2, 8),
                                   task_idle=lambda story, chapters: chapters != (2,))
        with Repository(self.database) as repo:
            self.assertEqual([t.status for t in repo.tasks()], [
                Status.RENDERING, Status.RENDERING, Status.RENDER_FAILED, Status.PENDING])

    def test_render_disconnect_keeps_slot_until_gpu_task_stops(self):
        self.make_story("story", [{"n": 1}])
        with Repository(self.database) as repo:
            repo.enqueue(planning.plan_story("story", 1))

        def disconnected(story, chapters):
            raise RuntimeError("SSH connection lost")

        render_worker.run_once(self.database, renderer=disconnected, resources=lambda: (8, 8),
                               task_idle=lambda *_: False)
        with Repository(self.database) as repo:
            self.assertEqual(repo.tasks()[0].status, Status.RENDERING)
        render_worker.run_once(self.database, resources=lambda: None, task_idle=lambda *_: True)
        with Repository(self.database) as repo:
            self.assertEqual(repo.tasks()[0].status, Status.RENDER_FAILED)

    def test_disabled_workers_do_not_claim_tasks(self):
        with Repository(self.database) as repo:
            repo.enqueue([PlannedTask("one", (1,), Status.PENDING),
                          PlannedTask("two", (1,), Status.RENDERED)])
        self.worker_cfg["render"]["enabled"] = False
        self.worker_cfg["upload"]["enabled"] = False
        render_worker.run_once(self.database, resources=lambda: self.fail("checked resources"))
        upload_worker.run_once(self.database, client=lambda **kw: self.fail("called YouTube"))
        with Repository(self.database) as repo:
            self.assertEqual([t.status for t in repo.tasks()], [Status.PENDING, Status.RENDERED])

    def test_retry_deadline_and_independent_chapter_checkpoints(self):
        now = int(datetime(2026, 12, 19, 7, 29, tzinfo=timezone.utc).timestamp())
        self.assertEqual(upload_worker.retry_at(RuntimeError("temporary"), now), now + 7200)
        error = QuotaExceeded()
        error.__cause__ = RuntimeError("quota")
        error.__cause__.content = b"quotaExceeded"
        self.assertEqual(upload_worker.retry_at(error, now), now + 31 * 60)
        self.make_story("story", [{"n": 1}, {"n": 2}])
        first = storage.load_json(storage.story_dir("story") / "book.json")["chapters"][0]
        storage.set_status("story", 2, "packaged")
        first.update(youtube_id="video", status="uploaded")
        storage.save_chapters("story", [first])
        chapters = storage.load_json(storage.story_dir("story") / "book.json")["chapters"]
        self.assertEqual(chapters[0]["youtube_id"], "video")
        self.assertEqual(chapters[1]["status"], "packaged")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
