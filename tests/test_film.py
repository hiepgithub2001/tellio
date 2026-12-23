"""Film jobs and review gates with real SQLite, versioned media, and local FFmpeg."""

import json
import shutil
from contextlib import nullcontext
from functools import partial
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402
from tellio.adapters.ffmpeg import duration, ffmpeg  # noqa: E402
from tellio.film import archive, assembly, generation, import_take, planning, review, upscale  # noqa: E402
from tellio.film import project as film_project  # noqa: E402
from tellio.film.project import with_chinese, with_audio_line  # noqa: E402
from tellio.film.project import Project, read, review_assets, save  # noqa: E402
from tellio.film.web.app import create_app  # noqa: E402
from tellio.kernel.context import Context  # noqa: E402
from tellio.kernel.job import Done, Fatal, Job, Retry  # noqa: E402
from tellio.kernel.registry import HANDLERS, load_kinds  # noqa: E402
from tellio.kernel.store import JobStore  # noqa: E402


legacy_validate = partial(planning.validate, require_voice=False)


def draft():
    return {"title": "Test scene", "style": "Drama",
            "assets": [{"category": "characters", "id": "actor", "prompt": "A man. Face: oval, dark eyes. Clothing: grey coat."}],
            "scenes": [{"id": "001", "title": "Scene", "shots": [
                {"id": f"{n:03d}", "seconds": 1, "still": "Portrait", "motion": "Slow pan", "assets": ["actor"],
                 "dialogue": ""} for n in range(1, 5)]}]}


class FilmTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = Project("story", "0001", self.root / "ai-films")
        source = self.root / "stories/story/chapters/0001/clean.txt"
        source.parent.mkdir(parents=True)
        source.write_text("A scene")
        self.store = JobStore(self.root / "jobs.sqlite3")
        self.addCleanup(self.store.close)
        with patch.object(planning, "validate", legacy_validate):
            self.plan_id = planning.submit(self.store, "story", "0001", draft(), self.project.root)
        with patch.object(planning, "ROOT", self.root), patch.object(planning, "validate", legacy_validate):
            planning.build(self.project, "v001")
        self.store.claim(self.plan_id)
        self.store.finish(self.plan_id, Done())

    def jobs(self, kind):
        return [j for j in self.store.all().values() if j.kind == kind]

    def complete(self, job, path, **extra):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(b"media")
        manifest = path.with_suffix(".json")
        save(manifest, {"artifact": self.project.manifest(path), "input_hash": "test", **extra})
        self.store.save_checkpoint(job.id, {"manifest": self.project.relative(manifest)})
        self.store.claim(job.id)
        self.store.finish(job.id, Done())

    def complete_reference(self, job, asset):
        directory = self.project.asset_dir(asset, job.payload["version"])
        directory.mkdir(parents=True, exist_ok=True)
        extras = []
        for name in ("profile.png", "body.png", "voice.wav"):
            path = directory / name
            path.write_bytes(b"media")
            extras.append(self.project.manifest(path))
        self.complete(job, directory / "front.png", extras=extras, voice=job.payload["voice"])

    def prepare(self):
        p = self.project
        review.approve_plan(p, self.store, 0)
        review.approve_plan(p, self.store, 0)  # repeated request is safe
        self.assertEqual(len(self.jobs("film_reference")), 1)
        asset = p.plan()["assets"][0]
        self.complete_reference(self.jobs("film_reference")[0], asset)
        review.review_asset(p, self.store, "actor", 1, "approve")
        self.assertEqual(len(self.jobs("film_keyframe")), 4)
        for job in self.jobs("film_voice"):
            self.complete(job, p.audio(job.payload), duration=1)
        for job in self.jobs("film_keyframe"):
            self.complete(job, p.keyframe(job.payload))

    def approve_stills(self):
        review.review_stills(self.project, self.store, "001", [{"shot": f"{n:03d}", "expected_revision": 0,
                                                                "verdict": "approve"} for n in range(1, 5)])

    def complete_take(self, shot, take="t001"):
        job = next(j for j in self.jobs("film_check") if j.payload["shot"] == shot and j.payload["take"] == take)
        clip = self.store.get(job.depends_on[0])
        self.store.claim(clip.id)
        self.store.finish(clip.id, Done())
        self.complete(job, self.project.take_dir(job.payload) / "preview.mp4")
        return job

    def test_videos_are_kept_at_1080p_from_flow_or_the_gpu(self):
        from tellio.adapters import flow_browser
        cfg = {"export_width": 1920, "width": 1280, "height": 704, "flow_video_resolution": "720p"}
        self.assertEqual(upscale.output_size(cfg), (1920, 1056))
        target = self.root / "clip.mp4.part"

        class Flow:
            def __init__(self, paid):
                self.paid, self.calls = paid, []

            def download(self, asset, path, resolution, upscaled=False):
                self.calls.append((resolution, upscaled))
                if upscaled and self.paid:
                    raise flow_browser.CostsCredits("costs credits")
                path.write_bytes(b"video")

        free = Flow(False)
        self.assertEqual(upscale.download_1080(free, "vid", target, cfg, "tellio/1"), "flow")
        self.assertEqual(free.calls, [("1080p", True)])
        paid = Flow(True)
        with patch.object(upscale, "gpu_upscale") as gpu:
            self.assertEqual(upscale.download_1080(paid, "vid", target, cfg, "tellio/1", self.root / "clip-720p.mp4"), "gpu")
        self.assertEqual(paid.calls, [("1080p", True), ("720p", False)])   # never the paid option
        gpu.assert_called_once_with(self.root / "clip-720p.mp4", target, cfg, "tellio/1")

    def test_the_gpu_upscale_button_replaces_the_take_and_asks_for_approval_again(self):
        p = self.project
        self.prepare()
        self.approve_stills()
        check = self.complete_take("001")
        review.review_take(p, self.store, "001", "001", 1, "approve")
        sel = p.selection("001", "001")
        review.review_take(p, self.store, "001", "001", len(sel["reviews"]), "upscale")
        job = self.jobs("film_upscale")[0]
        self.assertEqual(job.payload, review.take_payload(p, "001", "001", sel))
        load_kinds(["film_upscale"])
        directory = p.take_dir(job.payload)
        clip = directory / "clip.mp4"
        clip.write_bytes(b"media")
        save(directory / "result.json", {"artifact": p.manifest(clip), "provider": "flow"})

        def gpu(source, target, cfg, prefix):
            self.assertEqual(source, clip)
            target.write_bytes(b"1080p")

        rebuilt = []
        with patch.object(upscale, "gpu_upscale", gpu), \
                patch.object(assembly, "check", lambda project, job, ctx: rebuilt.append(job.id)):
            upscale.gpu_take(p, job, Context(self.store, job))
        self.assertEqual(rebuilt, [check.id])
        self.assertEqual(((directory / "clip.mp4").read_bytes(), (directory / "clip-720p.mp4").read_bytes()),
                         (b"1080p", b"media"))
        self.assertEqual(read(directory / "result.json")["upscale"], "gpu")
        sel = p.selection("001", "001")
        self.assertEqual((sel["take_approved"], sel["upscale"]), (None, "gpu"))
        with self.assertRaisesRegex(ValueError, "already upscaled"):
            review.review_take(p, self.store, "001", "001", len(sel["reviews"]), "upscale")

    def check_film_upload(self, job):
        """The video through the API (ytb_clip_upload), then thumbnail, playlist and subtitles in Studio."""
        from contextlib import contextmanager
        from tellio.kinds.ytb_clip_upload import film
        from tellio.kinds.ytb_metadata_upload import studio
        p = self.project
        (p.export_dir("v001") / "episode.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nXin chào\n")
        yt = MagicMock()
        yt.playlists().list().execute.return_value = {"items": [{"id": "PL1", "snippet": {"title": "Quan Khí (Phim)"}}]}
        with patch.object(film.Project, "from_payload", lambda payload: p), \
                patch.object(film, "metadata", lambda project, srt: {"snippet": {}}), \
                patch.object(film, "prepare_resumable", side_effect=[film.QuotaExceeded, {"id": "vid1"}]):
            with self.assertRaises(film.QuotaExceeded):
                film.upload_clip(job, Context(self.store, job), lambda interactive: yt)
            self.assertEqual(job.checkpoint, {"playlist_id": "PL1", "playlist_name": "Quan Khí (Phim)"})
            self.assertEqual(film.upload_clip(job, Context(self.store, job), lambda interactive: yt), Done())
        self.assertEqual(job.checkpoint, {"playlist_id": "PL1", "playlist_name": "Quan Khí (Phim)", "youtube_id": "vid1"})
        self.assertEqual(p.state()["export"]["youtube_id"], "vid1")
        yt.captions.assert_not_called()
        yt.thumbnails.assert_not_called()
        yt.playlistItems.assert_not_called()
        with patch.object(film.Project, "from_payload", lambda payload: p), \
                patch.object(film, "prepare_resumable") as again:   # a rerun never uploads a second video
            film.upload_clip(job, Context(self.store, job), lambda interactive: yt)
        again.assert_not_called()

        metadata = next(j for j in self.store.all().values() if j.kind == "ytb_metadata_upload" and job.id in j.depends_on)
        self.store.claim(metadata.id)
        calls = []

        class Studio:
            def details(self, video_id, thumbnail=None, playlist=None):
                calls.append(("details", video_id, playlist))

            def subtitles(self, video_id, srt):
                if ("subtitles", "failed") not in calls:   # the first try fails
                    calls.append(("subtitles", "failed"))
                    raise RuntimeError("Studio did not show an expected control")
                calls.append(("subtitles", video_id, srt.name))

        @contextmanager
        def connection(url):
            yield Studio()
        load_kinds(["ytb_metadata_upload"])
        handler = HANDLERS["ytb_metadata_upload"]({"retry_after_min": 30})
        with patch.object(studio.Project, "from_payload", lambda payload: p), \
                patch.object(studio, "thumbnail", lambda project, target: None), \
                patch.object(studio.studio_browser, "connection", connection):
            self.assertIsInstance(handler.run(metadata, Context(self.store, metadata)), Retry)
            self.assertEqual(metadata.checkpoint, {"youtube_thumbnail": True, "youtube_playlist": True, "failures": 1})
            self.assertEqual(handler.run(metadata, Context(self.store, metadata)), Done())
        self.assertEqual(calls, [("details", "vid1", "Quan Khí (Phim)"), ("subtitles", "failed"),
                                 ("subtitles", "vid1", "episode.srt")], "a retry does only what is left")
        self.assertTrue(metadata.checkpoint["youtube_captions"])

    def test_a_film_upload_has_a_description_tags_subtitles_and_a_thumbnail(self):
        from tellio.kinds.ytb_clip_upload import film
        p = self.project
        srt = p.export_dir("v001") / "episode.srt"
        srt.parent.mkdir(parents=True, exist_ok=True)
        srt.write_text("1\n00:00:00,000 --> 00:00:04,000\nAnh là cán sự ở xã.\n\n2\n00:00:05,000 --> 00:00:06,000\nỪ.\n")
        with patch.object(film, "load_json", lambda path: {"title": "Quan Khí"}):
            meta = film.metadata(p, srt)
        text = meta["snippet"]["description"]
        self.assertIn("Anh là cán sự ở xã.", text)   # no summary_vi: the opening narration
        self.assertNotIn("Ừ.", text)
        self.assertIn("Nhân vật: actor.", text)
        self.assertIn("#QuanKhí", text)
        self.assertEqual(meta["snippet"]["tags"][:2], ["Quan Khí", "actor"])
        self.assertTrue(meta["status"]["containsSyntheticMedia"])
        self.assertEqual(film.summary(p, p.export_dir("v009") / "none.srt"), "")
        from tellio.kinds.ytb_metadata_upload import studio
        self.assertIsNone(studio.thumbnail(p, self.root / "thumb.jpg"))   # no approved still yet
        self.prepare()
        self.approve_stills()
        from PIL import Image
        still = self.root / "still.png"
        Image.new("RGB", (1376, 768)).save(still)
        with patch.object(p, "verify", lambda artifact: still):
            image = studio.thumbnail(p, self.root / "thumb.jpg")
        with Image.open(image) as picture:
            self.assertEqual((picture.format, picture.size), ("JPEG", (1280, 720)))
        srt.unlink()
        job = MagicMock(payload={"film": True, "story": p.story, "episode": p.episode, "version": "v001"}, checkpoint={})
        with patch.object(film.Project, "from_payload", lambda payload: p), self.assertRaisesRegex(FileNotFoundError, "subtitles"):
            film.upload_clip(job, None, lambda interactive: MagicMock())

    def test_approval_retake_and_final_export(self):
        p = self.project
        self.assertFalse(self.jobs("film_clip"))
        self.prepare()
        self.approve_stills()
        # Every approved still queues its video at once.
        self.assertEqual(len(self.jobs("film_clip")), 4)
        self.assertEqual(len(self.jobs("film_check")), 4)
        self.complete_take("001")
        review.review_take(p, self.store, "001", "001", 1, "reject", "Face drift")
        review.review_take(p, self.store, "001", "001", 1, "reject", "Face drift")
        self.assertEqual(len(self.jobs("film_clip")), 5)
        self.complete_take("001", "t002")
        review.review_take(p, self.store, "001", "001", 2, "approve")
        for shot in ("002", "003"):
            self.complete_take(shot)
            review.review_take(p, self.store, "001", shot, 1, "approve")
        self.assertEqual(len(self.jobs("film_clip")), 5)
        self.assertFalse(self.jobs("film_merge"))
        self.complete_take("004")
        review.review_take(p, self.store, "001", "004", 1, "approve")
        merge = self.jobs("film_merge")[0]
        self.assertEqual(len(merge.depends_on), 4)
        frozen = read(p.export_dir("v001") / "selection.json")
        self.assertIn("t002", frozen["shots"][0]["take"]["path"])
        self.complete(merge, p.export_dir("v001") / "episode.mp4")
        with self.assertRaisesRegex(ValueError, "Pick a playlist"):
            review.upload_export(p, self.store, p.state()["revision"], "v001")
        review.upload_export(p, self.store, p.state()["revision"], "v001", playlist_name="Quan Khí (Phim)")
        self.assertTrue(p.state()["export"]["approved"])
        upload = self.store.get(p.state()["export"]["upload_job"])
        self.assertEqual((upload.kind, upload.priority, upload.payload["playlist_name"], upload.payload["version"]),
                         ("ytb_clip_upload", 1, "Quan Khí (Phim)", "v001"))
        self.check_film_upload(upload)
        path = p.export_dir("v001") / "manifest.json"
        manifest = read(p.export_dir("v001") / "episode.json")
        save(path, {**manifest, "shots": frozen["shots"]})
        archived = archive.archive(p, self.root / "archive")
        self.assertTrue((archived / "archive.json").is_file())
        self.assertEqual(archive.archive(p, self.root / "archive"), archived)
        removed = review.cleanup(p, self.store, p.state()["export"]["approved_at"] + 15 * 86400)
        self.assertTrue(any("t001/preview.mp4" in path for path in removed))
        with self.assertRaises(ValueError):
            review.review_take(p, self.store, "001", "001", 1, "approve")
        review.revise_still(p, self.store, "001", "001", 3, "Different composition", {"seconds": 2})
        self.assertFalse(p.state()["export"]["approved"])
        self.assertIsNone(p.selection("001", "001")["still_approved"])
        self.assertEqual(p.spec("001", "001", "v002")["seconds"], 2)
        # The speaker can be changed: a character speaks on camera, "" makes the line narration.
        rev = p.selection("001", "001")["revision"]
        review.revise_still(p, self.store, "001", "001", rev, "He speaks it", {"speaker": "actor"})
        self.assertEqual(p.spec("001", "001", "v003")["speaker"], "actor")
        review.revise_still(p, self.store, "001", "001", rev + 1, "A thought, not spoken", {"speaker": ""})
        self.assertNotIn("speaker", p.spec("001", "001", "v004"))
        with self.assertRaisesRegex(ValueError, "series character"):
            review.revise_still(p, self.store, "001", "001", rev + 2, "Nobody", {"speaker": "nobody"})
        # An approved take can still be retaken: the approval and the export approval are cleared.
        review.review_take(p, self.store, "001", "002", p.selection("001", "002")["revision"], "reject",
                           "It is his thought", "thought")
        self.assertEqual(p.selection("001", "002")["take"], "t002")
        self.assertEqual(p.selection("001", "002")["delivery"], "thought")
        retake = [j for j in self.jobs("film_clip") if j.payload["shot"] == "002" and j.payload["take"] == "t002"]
        self.assertEqual(retake[0].payload["delivery"], "thought")
        with self.assertRaisesRegex(ValueError, "speech or thought"):
            review.review_take(p, self.store, "001", "002", p.selection("001", "002")["revision"], "reject", "x", "sing")
        self.assertIsNone(p.selection("001", "002")["take_approved"])
        self.assertFalse(p.state()["export"]["approved"])

    def test_still_rejection_and_recovery(self):
        self.prepare()
        review.review_stills(self.project, self.store, "001", [{"shot": "001", "expected_revision": 0,
                                                                "verdict": "reject", "feedback": "Wardrobe"}])
        self.assertFalse(self.jobs("film_clip"))
        self.assertEqual(self.project.selection("001", "001")["keyframe"], "k002")
        self.assertEqual(len(self.jobs("film_keyframe")), 5)
        with self.project.lock():
            review.sync(self.project, self.store)
        self.assertEqual(len(self.jobs("film_keyframe")), 5)
        with self.assertRaises(ValueError):
            review.review_stills(self.project, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])

    def test_an_approved_still_is_redone_from_the_video_step(self):
        self.prepare()
        p = self.project
        with self.assertRaisesRegex(ValueError, "approved still"):
            review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "redo",
                                                         "feedback": "Facing the boss"}])
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])
        sel = p.selection("001", "001")
        clips, voices = len(self.jobs("film_clip")), len(self.jobs("film_voice"))
        with self.assertRaises(ValueError):   # a plain reject still refuses an approved still
            review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 1, "verdict": "reject",
                                                         "feedback": "Facing the boss"}])
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 1, "verdict": "redo",
                                                     "feedback": "Facing the boss"}])
        after = p.selection("001", "001")
        self.assertEqual((after["version"], after["keyframe"], after["take"]), (sel["version"], "k002", "t002"))
        self.assertIsNone(after["still_approved"])
        self.assertEqual(after["still_feedback"], "Facing the boss")
        self.assertEqual(len(self.jobs("film_voice")), voices, "the voice is kept")
        self.assertEqual(len(self.jobs("film_clip")), clips, "no video until the new still is approved")
        self.assertEqual(self.jobs("film_keyframe")[-1].payload["feedback"], "Facing the boss")
        # A moment picked alone on a redo is a change, and becomes the shot's continues_from (003 followed 002).
        review.review_stills(p, self.store, "001", [{"shot": "003", "expected_revision": 0, "verdict": "approve"}])
        review.review_stills(p, self.store, "001", [{"shot": "003", "expected_revision": 1, "verdict": "redo",
                                                     "continues_from": "001/001"}])
        moved = p.selection("001", "003")
        self.assertEqual((moved["continues_from"], moved["keyframe"], moved["still_approved"]), ("001/001", "k002", None))
        self.assertEqual(p.current_plan()["scenes"][0]["shots"][2]["continues_from"], "001/001")
        self.assertEqual(self.jobs("film_keyframe")[-1].payload["shot"], "003")

    def test_a_voice_longer_than_its_video_is_sped_up_to_fit_up_to_the_limit(self):
        # 22 Dec: 004/003's narration was 6.4 s in a 6 s shot and blocked the still's approval.
        for video, spoken in ((6.02, 6.4), (6.02, 7.3), (6.02, 5)):
            audio = self.root / f"line-{spoken}.wav"
            ffmpeg("-f", "lavfi", "-i", "sine=frequency=300:sample_rate=24000", "-t", str(spoken), str(audio))
            path, length, speed = assembly.fit_voice(audio, duration(audio), video, self.root / f"fit-{spoken}.wav")
            if spoken < video:
                self.assertEqual((path, speed, round(length, 2)), (audio, 1.0, spoken))     # left alone
            else:
                self.assertEqual(path, self.root / f"fit-{spoken}.wav")
                self.assertLessEqual(length, video)
                self.assertGreater(length, video - 0.2)
                self.assertAlmostEqual(speed, spoken / (video - 0.05), places=2)
                self.assertAlmostEqual(duration(audio), spoken, places=1)          # the raw voice is kept
        audio = self.root / "too-long.wav"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=300:sample_rate=24000", "-t", "7.6", str(audio))
        with self.assertRaisesRegex(ValueError, "more than 1.25x"):
            assembly.fit_voice(audio, duration(audio), 6.02, self.root / "x.wav")

    def test_voice_candidates_include_local_clones(self):
        voices = self.root / "voices"
        voices.mkdir()
        (voices / "basic.wav").touch()
        (voices / "cdwhy.wav").touch()
        (voices / "ignored.txt").touch()
        with patch.object(review, "ROOT", self.root):
            options = review.voice_options()
        self.assertEqual(options[0], "cdwhy")
        self.assertIn("basic", options)
        self.assertEqual(options.count("cdwhy"), 1)
        self.assertNotIn("ignored", options)

    def test_each_listed_voice_plays_a_six_second_sample_cut_once(self):
        # 22 Dec: changing a character's voice kept playing the cdwhy candidate; the page now plays a
        # six-second sample of the chosen voice, cut once from its saved recording at a pause.
        import numpy as np
        import soundfile as sf
        rate = 8000
        speech = np.concatenate([np.full(int(5.6 * rate), 0.5), np.zeros(int(0.2 * rate)), np.full(10 * rate, 0.5)])
        (self.root / "voice_test").mkdir()
        sf.write(self.root / "voice_test" / "Thanh Bình.wav", speech, rate)
        (self.root / "voices").mkdir()
        sf.write(self.root / "voices" / "cdwhy.wav", np.full(3 * rate, 0.5), rate)
        self.prepare()
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        with patch.object(review, "ROOT", self.root), \
                patch.object(review, "load_config", return_value={"voice": "cdwhy", "candidates": ["Thanh Bình", "Mai Anh"]}):
            self.assertEqual(client.get("/api/voices/Thanh Bình/sample", headers=headers).status_code, 200)
            clip = self.root / "voices" / "samples" / "Thanh Bình.wav"
            self.assertAlmostEqual(sf.info(clip).duration, 5.7, delta=0.1)     # ends in the pause, not mid-word
            stamp = clip.stat().st_mtime_ns
            client.get("/api/voices/Thanh Bình/sample", headers=headers)
            self.assertEqual(clip.stat().st_mtime_ns, stamp)                    # cut once, then reused
            self.assertAlmostEqual(sf.info(review.voice_sample("cdwhy")).duration, 3, delta=0.01)
            self.assertEqual(client.get("/api/voices/Mai Anh/sample", headers=headers).status_code, 404)
            self.assertEqual(client.get("/api/voices/..%2Fsecret/sample", headers=headers).status_code, 404)
            self.assertEqual(client.get("/api/voices/cdwhy/sample").status_code, 403)

    def test_api_auth_and_media_path(self):
        self.prepare()
        app = create_app(self.project.root, self.store.path, "owner@example.test")
        client = TestClient(app)
        headers = {"Tailscale-User-Login": "owner@example.test"}
        self.assertEqual(client.get("/api/episodes").status_code, 403)
        self.assertEqual(client.get("/api/episodes", headers=headers).json(), [{"story": "story", "episode": "0001"}])
        url = "/api/episodes/story/0001"
        response = client.get(url, headers=headers)
        self.assertEqual(client.get(url, headers={**headers, "If-None-Match": response.headers["etag"]}).status_code, 304)
        overview = response.json()
        ref = next(j for j in overview["jobs"] if j["kind"] == "film_reference")
        artifact = url + "/artifacts/" + ref["media"][0]["id"]
        self.assertEqual(client.get(artifact, headers=headers).content, b"media")
        partial = client.get(artifact, headers={**headers, "Range": "bytes=0-1"})
        self.assertEqual((partial.status_code, partial.content), (206, b"me"))
        self.assertIn("private", partial.headers["cache-control"])
        self.assertEqual(client.get(artifact).status_code, 403)
        self.assertEqual(client.get(url + "/artifacts/unknown", headers=headers).status_code, 404)
        with patch("tellio.film.web.app.request_dispatch") as dispatch:
            self.assertEqual(client.post(url + "/sync", headers=headers).status_code, 403)
            dispatch.assert_not_called()
            self.assertEqual(client.post(url + "/sync", headers={**headers, "X-Tellio-Review": "1"}).status_code, 200)
            dispatch.assert_called_once_with(self.store.path)
        self.assertEqual(client.get("/", headers=headers).status_code, 200)
        self.assertRaises(ValueError, self.project.path, "../secrets/token")

    def test_series_catalog_and_review_compression(self):
        self.prepare()
        self.assertTrue(all(job.priority == 1 for job in self.store.all().values()))
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        self.assertEqual(client.get("/api/series", headers=headers).json(), [{"story": "story", "title": "Story"}])
        self.assertEqual(client.get("/api/series/story").status_code, 403)
        self.assertEqual(client.get("/api/series/missing", headers=headers).status_code, 404)
        catalog = client.get("/api/series/story", headers=headers).json()
        chapter = catalog["chapters"][0]
        self.assertEqual((chapter["episode"], chapter["approved"], chapter["total"], chapter["waiting"], chapter["status"]),
                         ("0001", 0, 4, 4, "Storyboard review"))
        self.assertEqual(catalog["assets"][0]["chapters"][0]["approved"], True)
        self.approve_stills()
        chapter = client.get("/api/series/story", headers=headers).json()["chapters"][0]
        self.assertEqual((chapter["waiting"], chapter["status"]), (0, "In production"))
        response = client.get("/api/episodes/story/0001", headers={**headers, "Accept-Encoding": "gzip"})
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertEqual(client.get("/api/episodes/story/0001",
                                    headers={**headers, "If-None-Match": response.headers["etag"]}).status_code, 304)
        token = response.json()["token"]
        updates = "/api/episodes/story/0001/updates"
        self.assertEqual(client.get(updates, params={"since": token}, headers=headers).status_code, 304)
        clip = self.jobs("film_clip")[0]
        self.store.block(clip.id, "test resource limit")
        delta = client.get(updates, params={"since": token}, headers=headers).json()
        self.assertEqual(delta["changes"], {})
        self.assertEqual([j["id"] for j in delta["jobs"]], [clip.id])
        self.assertEqual(delta["jobs"][0]["blocked"], "test resource limit")
        self.assertEqual(client.get(updates, params={"since": "expired"}, headers=headers).json()["snapshot"]["token"],
                         delta["token"])
        self.store.block(clip.id, None)
        for story, episode in (("story", "0002"), ("other", "0001")):
            project = Project(story, episode, self.project.root)
            source = self.root / "stories" / story / "chapters" / episode / "clean.txt"
            source.parent.mkdir(parents=True)
            source.write_text("Another scene")
            with patch.object(planning, "ROOT", self.root), patch.object(planning, "validate", legacy_validate):
                planning.submit(self.store, story, episode, draft(), project.root)
                planning.build(project, "v001")
        catalog = client.get("/api/series/story", headers=headers).json()
        self.assertEqual([c["episode"] for c in catalog["chapters"]], ["0001", "0002"])
        self.assertEqual(catalog["chapters"][1]["status"], "Screenplay review")
        self.assertEqual([c["episode"] for c in catalog["assets"][0]["chapters"]], ["0001", "0002"])
        self.assertEqual([c["episode"] for c in client.get("/api/series/other", headers=headers).json()["chapters"]], ["0001"])
        manual, _ = self.store.add("ytb_clip_upload", {"story": "story", "chapters": [1]}, priority=0)
        film_upload, _ = self.store.add("ytb_clip_upload", {"film": True, "story": "other", "episode": "0001", "version": "v001"})
        response = client.get("/api/jobs", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get("/api/jobs").status_code, 403)
        self.assertEqual(client.get("/api/jobs", headers={**headers, "If-None-Match": response.headers["etag"]}).status_code, 304)
        jobs = {j["id"]: j for j in response.json()["jobs"]}
        self.assertEqual({(j["payload"]["story"], j["payload"]["episode"]) for j in jobs.values()},
                         {("story", "0001"), ("story", "0002"), ("other", "0001")})
        page = client.get("/api/jobs?limit=1&story=story&episode=0001", headers=headers).json()
        self.assertEqual(page["total"], len(jobs))
        self.assertEqual(page["filtered"], sum(page["counts"].values()))
        self.assertTrue(all(j["payload"]["story"] == "story" and j["payload"]["episode"] == "0001" for j in page["jobs"]))
        self.assertLessEqual(len(page["jobs"]), 5)
        self.assertIn("other", page["facets"]["stories"])
        second = client.get("/api/jobs?limit=1&story=story&episode=0001&done=1", headers=headers).json()
        self.assertEqual(second["pages"]["done"], 1)
        self.assertNotEqual([j["id"] for j in page["jobs"] if j["status"] == "done"],
                            [j["id"] for j in second["jobs"] if j["status"] == "done"])
        self.assertNotIn(manual, jobs)
        self.assertIn(film_upload, jobs)
        self.assertFalse(jobs[film_upload]["retryable"])
        self.assertTrue(all("media" not in j and "references" not in j for j in jobs.values()))
        with patch("tellio.film.web.app.request_dispatch") as dispatch:
            post_headers = {**headers, "X-Tellio-Review": "1"}
            self.assertEqual(client.post("/api/jobs/dispatch", headers=headers).status_code, 403)
            self.assertEqual(client.post("/api/jobs/dispatch", headers=post_headers).status_code, 200)
            # Jobs > Other: a job the Studio did not make is retried only once it has failed.
            self.assertEqual(client.post(f"/api/jobs/{manual}/retry", headers=post_headers).status_code, 409)
            clip = self.jobs("film_clip")[0]
            self.assertEqual(client.post(f"/api/jobs/{clip.id}/retry", headers=post_headers).status_code, 200)
            self.assertEqual(dispatch.call_count, 2)
            self.store.claim(manual)
            self.store.finish(manual, Fatal("quotaExceeded"))
            self.assertEqual(client.post(f"/api/jobs/{manual}/retry", headers=post_headers).status_code, 200)
            self.assertEqual(self.store.get(manual).status, "pending")
            self.assertEqual(client.post("/api/jobs/99999/retry", headers=post_headers).status_code, 404)
            # Jobs page "Priority +1": only a pending job moves up.
            raised = client.post(f"/api/jobs/{manual}/priority", headers=post_headers)
            self.assertEqual((raised.status_code, raised.json()["priority"]), (200, 1))
            self.assertEqual(self.store.get(manual).priority, 1)
            lowered = [client.post(f"/api/jobs/{manual}/priority", json={"step": -1}, headers=post_headers).json()["priority"]
                       for _ in range(2)]
            self.assertEqual(lowered, [0, 0], "never below 0")
            self.assertEqual(client.post(f"/api/jobs/{manual}/priority", json={"step": 5}, headers=post_headers).status_code, 422)
            self.assertEqual(client.post(f"/api/jobs/{manual}/priority", headers=headers).status_code, 403)
            self.store.claim(manual)
            self.assertEqual(client.post(f"/api/jobs/{manual}/priority", headers=post_headers).status_code, 409)
            self.assertEqual(client.post("/api/jobs/99999/priority", headers=post_headers).status_code, 404)
        other = client.get("/api/jobs/other", headers=headers)
        self.assertEqual(client.get("/api/jobs/other").status_code, 403)
        others = {j["id"]: j for j in other.json()["jobs"]}
        self.assertIn(manual, others)
        self.assertNotIn(film_upload, others)
        self.assertTrue(others[manual]["other"])
        self.assertEqual(others[manual]["payload"], {"story": "story", "chapters": "Chapter 1"})
        self.assertEqual(client.get("/api/jobs/other", headers={**headers, "If-None-Match": other.headers["etag"]}).status_code, 304)

    def test_chapter_labels(self):
        from tellio.film.web.app import chapter_label
        self.assertEqual(chapter_label(list(range(402, 452))), "Chapters 402–451")
        self.assertEqual(chapter_label([7, 1, 2, 3]), "Chapters 1–3, 7")
        self.assertEqual(chapter_label([]), "")

    def test_studio_pwa_assets(self):
        from io import BytesIO
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        home = client.get("/", headers=headers)
        self.assertIn('rel="manifest" href="/manifest.webmanifest"', home.text)
        self.assertIn("<title>Tellio Studio</title>", home.text)
        response = client.get("/manifest.webmanifest", headers=headers)
        self.assertEqual(response.headers["content-type"], "application/manifest+json")
        manifest = response.json()
        self.assertEqual((manifest["name"], manifest["start_url"], manifest["display"]), ("Tellio Studio", "/", "standalone"))
        for size in (180, 192, 512):
            url = f"/icons/{size}.png"
            icon = client.get(url, headers=headers)
            self.assertEqual(icon.headers["content-type"], "image/png")
            with Image.open(BytesIO(icon.content)) as image:
                self.assertEqual(image.size, (size, size))
            self.assertEqual(client.get(url).status_code, 403)
        self.assertEqual(client.get("/icons/123.png", headers=headers).status_code, 404)
        worker = client.get("/service-worker.js", headers=headers)
        self.assertEqual(worker.status_code, 200)
        self.assertIn("application/javascript", worker.headers["content-type"])
        self.assertEqual(client.get("/service-worker.js").status_code, 403)
        self.assertEqual(client.get("/manifest.webmanifest").status_code, 403)

    def test_review_thumbnail_and_new_media_after_cache(self):
        self.prepare()
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        url = "/api/episodes/story/0001"
        response = client.get(url, headers=headers)
        ref = next(j for j in response.json()["jobs"] if j["kind"] == "film_reference")
        client.get(url + "/artifacts/" + ref["media"][0]["id"], headers=headers)
        review.review_stills(self.project, self.store, "001", [{"shot": "001", "expected_revision": 0,
                                                                "verdict": "reject", "feedback": "New image"}])
        keyframe = self.jobs("film_keyframe")[-1]
        path = self.project.keyframe(keyframe.payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1536, 864), "blue").save(path)
        self.complete(keyframe, path)
        updated = client.get(url, headers={**headers, "If-None-Match": response.headers["etag"]})
        self.assertEqual(updated.status_code, 200)
        job = next(j for j in updated.json()["jobs"] if j["id"] == keyframe.id)
        artifact = url + "/artifacts/" + job["media"][0]["id"]
        preview = client.get(artifact + "?thumbnail=1", headers=headers)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["content-type"], "image/webp")
        from io import BytesIO
        with Image.open(BytesIO(preview.content)) as image:
            self.assertEqual(image.size, (768, 432))
        small = client.get(artifact + "?thumbnail=1&size=160", headers=headers)
        with Image.open(BytesIO(small.content)) as image:
            self.assertEqual(image.size, (160, 90))
        self.assertEqual(client.get(artifact, headers=headers).content, path.read_bytes())

    def test_episode_page_loads_after_a_done_jobs_output_is_deleted(self):
        self.prepare()
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        review.review_stills(self.project, self.store, "001", [{"shot": "001", "expected_revision": 0,
                                                                "verdict": "reject", "feedback": "New image"}])
        keyframe = self.jobs("film_keyframe")[-1]
        path = self.project.keyframe(keyframe.payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1536, 864), "blue").save(path)
        self.complete(keyframe, path)
        shutil.rmtree(path.parent)   # a shot redone: its old pictures removed by hand
        response = client.get("/api/episodes/story/0001", headers=headers)
        self.assertEqual(response.status_code, 200)
        job = next(j for j in response.json()["jobs"] if j["id"] == keyframe.id)
        self.assertEqual(job["media"], [])

    def test_screenplay_feedback_and_direct_edit_before_approval(self):
        p = self.project
        client = TestClient(create_app(p.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test", "X-Tellio-Review": "1"}
        url = "/api/episodes/story/0001"
        target = {"scene": "001", "shot": "001", "expected_revision": 0}
        note = {**target, "shot_revision": 0, "feedback": "Show his hesitation."}
        with patch("tellio.film.web.app.request_dispatch") as dispatch:
            for _ in range(2):
                response = client.post(url + "/plan/feedback", headers=headers, json=note)
                self.assertEqual(response.status_code, 200, response.text)
            dispatch.assert_not_called()
            edit = {**target, "still": "He watches the doorway", "dialogue": "Mình phải đợi thôi.",
                    "speaker": "actor", "dialogue_zh": "我只能等。", "delivery": "thought"}
            response = client.post(url + "/plan/shot", headers=headers, json=edit)
            self.assertEqual(response.status_code, 200, response.text)
            response = client.post(url + "/plan/shot", headers=headers, json=edit)
            self.assertEqual(response.status_code, 200, response.text)
            invalid = {**target, "expected_revision": 1, "seconds": 0}
            self.assertEqual(client.post(url + "/plan/shot", headers=headers, json=invalid).status_code, 422)
        overview = client.get(url, headers=headers).json()
        self.assertEqual(overview["plan"]["scenes"][0]["shots"][0]["still"], "He watches the doorway")
        self.assertEqual(overview["plan"]["scenes"][0]["shots"][0]["dialogue"], edit["dialogue"])
        self.assertEqual(p.selection("001", "001")["version"], "v002")
        self.assertEqual(len(p.state()["reviews"]), 2)
        self.assertFalse(p.state()["approved"])
        self.assertFalse(self.jobs("film_keyframe"))
        self.assertFalse(self.jobs("film_voice"))
        with self.assertRaises(ValueError):
            review.approve_plan(p, self.store, 0)
        changed = draft()
        changed["scenes"][0]["shots"][0]["still"] = "A new draft"
        with patch.object(planning, "validate", legacy_validate):
            planning.submit(self.store, "story", "0001", changed, p.root, revision="v002")
            with patch.object(planning, "ROOT", self.root):
                planning.build(p, "v002")
        self.assertEqual(p.selection("001", "001")["version"], "v003")
        self.assertEqual(p.state()["reviews"][0]["feedback"], note["feedback"])

    def test_review_480p_playback_and_progress(self):
        from tellio.adapters.ffmpeg import info
        self.prepare()
        self.approve_stills()
        job = next(j for j in self.jobs("film_check") if j.payload["shot"] == "001")
        path = self.project.take_dir(job.payload) / "preview.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24", "-t", "1", "-c:v", "libx264",
               "-preset", "ultrafast", str(path))
        self.complete_take("001")
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        url = "/api/episodes/story/0001"
        overview = client.get(url, headers=headers).json()
        check = next(j for j in overview["jobs"] if j["id"] == job.id)
        self.assertEqual(check["provider"], "NAS FFmpeg")
        self.assertIsNotNone(check["started_at"])
        artifact = url + "/artifacts/" + check["media"][0]["id"]
        response = client.get(artifact + "?quality=480p", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertLess(len(response.content), path.stat().st_size)
        proxy = next((self.store.path.parent / "film-review-cache").glob("*.mp4"))
        self.assertIn("854x480", info(proxy))
        partial = client.get(artifact + "?quality=480p", headers={**headers, "Range": "bytes=0-63"})
        self.assertEqual((partial.status_code, partial.content), (206, response.content[:64]))
        self.assertEqual(partial.headers["etag"], response.headers["etag"])
        self.assertEqual(client.get(artifact, headers=headers).content, path.read_bytes())
        from tellio.film.previews import prepare_preview, prepared_preview
        prepare_preview(path)
        prepared = prepared_preview(path)
        self.assertIsNotNone(prepared)
        self.assertIn("854x480", info(prepared))
        with patch("tellio.film.web.app.encode_preview", side_effect=AssertionError("already prepared")):
            self.assertEqual(client.get(artifact + "?quality=480p", headers=headers).content, prepared.read_bytes())

    def test_review_artifact_cache_tracks_wal_commits(self):
        self.prepare()
        self.assertEqual(self.store.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test"}
        url = "/api/episodes/story/0001"
        before = client.get(url, headers=headers).json()
        keyframe = next(j for j in before["jobs"] if j["kind"] == "film_keyframe")
        old_media = url + "/artifacts/" + keyframe["media"][0]["id"]
        self.assertEqual(client.get(old_media, headers=headers).status_code, 200)
        database_mtime = self.store.path.stat().st_mtime_ns

        self.approve_stills()
        take_job = self.complete_take("001")
        self.assertEqual(self.store.path.stat().st_mtime_ns, database_mtime)
        after = client.get(url, headers=headers).json()
        take = next(j for j in after["jobs"] if j["id"] == take_job.id)
        new_media = url + "/artifacts/" + take["media"][0]["id"]
        self.assertEqual(client.get(new_media, headers=headers).content, b"media")
        self.store.db.execute("UPDATE jobs SET status='failed' WHERE id=?", (keyframe["id"],))
        self.assertEqual(client.get(old_media, headers=headers).status_code, 404)

    def test_review_dispatch_after_dependency_jobs_are_saved(self):
        self.prepare()
        client = TestClient(create_app(self.project.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test", "X-Tellio-Review": "1"}
        url = "/api/episodes/story/0001"

        def verify_jobs(database):
            self.assertEqual(database, self.store.path)
            with JobStore(database) as store:
                clips = [j for j in store.all().values() if j.kind == "film_clip"]
                checks = [j for j in store.all().values() if j.kind == "film_check"]
                self.assertEqual(len(clips), 1)
                self.assertEqual(checks[0].depends_on, [clips[0].id])

        with patch("tellio.film.web.app.request_dispatch", side_effect=verify_jobs) as dispatch:
            response = client.post(url + "/scenes/001/approve-stills", headers=headers,
                                   json={"reviews": [{"shot": "001", "expected_revision": 0, "verdict": "approve"}]})
            self.assertEqual(response.status_code, 200)
            dispatch.assert_called_once_with(self.store.path)
            clip = self.jobs("film_clip")[0]
            overview = client.get(url, headers=headers).json()
            check = next(j for j in overview["jobs"] if j["kind"] == "film_check")
            self.assertEqual(check["depends_on"], [clip.id])
            self.assertEqual(check["waiting_on"], [clip.id])
            self.assertEqual(client.post(url + "/jobs/9999/retry", headers=headers).status_code, 404)
            self.assertEqual(dispatch.call_count, 1)
            self.assertEqual(client.post(url + f"/jobs/{clip.id}/retry", headers=headers).status_code, 200)
            self.assertEqual(dispatch.call_count, 2)

    def test_a_review_leaves_new_jobs_pending_while_another_job_runs(self):
        # 22 Dec: jobs from a review go into the queue as pending; the tick after the running job starts them.
        from tellio.film.web import app as web_app
        first, second = self.store.add("film_clip", {"n": 1})[0], self.store.add("film_clip", {"n": 2})[0]
        self.store.claim(first)
        with patch("subprocess.run") as run:
            web_app.request_dispatch(self.store.path)
            run.assert_not_called()
            self.store.finish(first, Done())
            web_app.request_dispatch(self.store.path)           # an idle queue is started at once
            run.assert_called_once()
        self.assertEqual(self.store.get(second).status, "pending")

    def test_superseded_film_jobs_cannot_be_retried(self):
        self.prepare()
        p = self.project
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])
        clip = self.jobs("film_clip")[0]
        check = self.jobs("film_check")[0]
        self.store.claim(clip.id)
        self.store.finish(clip.id, Fatal("Flow failed"))
        client = TestClient(create_app(p.root, self.store.path, "owner@example.test"))
        headers = {"Tailscale-User-Login": "owner@example.test", "X-Tellio-Review": "1"}
        url = "/api/episodes/story/0001"
        before = {j["id"]: j for j in client.get(url, headers=headers).json()["jobs"]}
        self.assertFalse(before[clip.id]["superseded"])
        review.revise_still(p, self.store, "001", "001", 1, "Different framing")
        after = {j["id"]: j for j in client.get(url, headers=headers).json()["jobs"]}
        self.assertTrue(after[clip.id]["superseded"])
        self.assertTrue(after[check.id]["superseded"])
        self.assertEqual(after[clip.id]["status"], "failed")
        load_kinds(["film_clip", "film_check"])
        with patch.object(film_project, "ROOT", self.root):
            for job in (clip, check):
                self.assertIn("superseded", HANDLERS[job.kind]({"peak": {}}).can_start(job))
        with patch("tellio.film.web.app.request_dispatch") as dispatch:
            for job in (clip, check):
                response = client.post(url + f"/jobs/{job.id}/retry", headers=headers)
                self.assertEqual(response.status_code, 409)
                self.assertIn("superseded", response.json()["detail"])
                response = client.post(f"/api/jobs/{job.id}/retry", headers=headers)
                self.assertEqual(response.status_code, 409)
            dispatch.assert_not_called()
        self.assertEqual(self.store.get(clip.id).status, "failed")
        self.assertEqual(self.store.get(check.id).status, "pending")

    def test_workflow_templates_and_registry(self):
        kinds = ["film_plan", "film_reference", "film_voice", "film_keyframe", "film_clip", "film_check", "film_merge"]
        load_kinds(kinds)
        self.assertTrue(all(k in HANDLERS for k in kinds))
        values = {"prompt": "test", "width": 1280, "height": 704, "seed": 1, "prefix": "test", "image": "ref.png", "frames": 25, "fps": 24}
        graph = generation.workflow("flux-klein.api.json", values, ["a.png", "b.png"])
        self.assertEqual(graph["10"]["inputs"]["positive"], ["28", 0])
        self.assertNotIn('"$', json.dumps(graph))
        self.assertEqual(generation.workflow("wan-ti2v.api.json", values)["7"]["inputs"]["length"], 25)

    def test_flow_resume_and_local_fallback(self):
        review.approve_plan(self.project, self.store, 0)
        job = self.jobs("film_reference")[0]
        cfg = {**generation.load_config("film.json"), "image_provider": "flow", "gpu_fallback": True}
        asset = self.project.plan()["assets"][0]
        target = self.project.asset_dir(asset, "v001") / "front.png"
        manifest = target.with_suffix(".json")
        client = MagicMock()
        client.open_project.return_value = "https://flow.google.com/project/test"
        client.prepare.return_value = ["reference"]
        client.wait.side_effect = [TimeoutError(), "generated"]
        client.download.side_effect = lambda _, path, __: Image.new("RGB", (32, 32), "blue").save(path)
        with (patch.object(generation, "load_config", return_value=cfg),
              patch.object(generation.flow_browser, "connection", return_value=nullcontext(client))):
            with self.assertRaises(TimeoutError):
                generation.render(self.project, job, Context(self.store, job), target, manifest, "Portrait", phase="front")
            resumed = self.store.get(job.id)
            generation.render(self.project, resumed, Context(self.store, resumed), target, manifest, "Portrait", phase="front")
        client.submit.assert_called_once()
        self.assertEqual(read(manifest)["provider"], "flow")
        self.assertEqual(resumed.checkpoint["front"]["flow_asset"], "generated")
        profile = target.with_name("profile.png")
        with (patch.object(generation, "load_config", return_value=cfg),
              patch.object(generation.flow_browser, "connection", side_effect=generation.flow_browser.Unavailable("Login required"))):
            with self.assertRaises(generation.LocalFallback):
                generation.render(self.project, resumed, Context(self.store, resumed), profile, profile.with_suffix(".json"),
                                  "Profile", [target], phase="profile")
        self.assertEqual(self.store.get(job.id).checkpoint["profile"]["provider"], "local")
        self.assertTrue(generation.uses_local(self.store.get(job.id), cfg))
        body = target.with_name("body.png")
        with (patch.object(generation, "load_config", return_value={**cfg, "gpu_fallback": False}),
              patch.object(generation.flow_browser, "connection", side_effect=generation.flow_browser.Unavailable("Login required"))):
            with self.assertRaisesRegex(ValueError, "GPU fallback is off: Login required"):
                generation.render(self.project, resumed, Context(self.store, resumed), body, body.with_suffix(".json"),
                                  "Body", [target], phase="body")
        self.assertNotEqual(self.store.get(job.id).checkpoint.get("body", {}).get("provider"), "local")

    def test_a_generation_flow_never_started_is_clicked_again(self):
        review.approve_plan(self.project, self.store, 0)
        job = self.jobs("film_reference")[0]
        cfg = {**generation.load_config("film.json"), "image_provider": "flow", "gpu_fallback": False}
        target = self.project.asset_dir(self.project.plan()["assets"][0], "v001") / "front.png"
        client = MagicMock()
        client.open_project.return_value = "https://flow.google.com/project/test"
        client.prepare.return_value = ["reference"]
        client.wait.side_effect = generation.flow_browser.NotStarted("no generation in progress")
        with (patch.object(generation, "load_config", return_value=cfg),
              patch.object(generation.flow_browser, "connection", return_value=nullcontext(client))):
            with self.assertRaises(generation.flow_browser.NotStarted):   # first attempt: retried
                generation.render(self.project, job, Context(self.store, job), target, target.with_suffix(".json"),
                                  "Portrait", phase="front")
        front = self.store.get(job.id).checkpoint["front"]
        self.assertNotIn("flow_before", front)    # so the retry clicks Generate again
        self.assertEqual(front["provider"], "flow")

    def test_a_refused_generation_is_clicked_again_on_a_retry_by_hand(self):
        # 22 Dec: jobs 768 and 780 kept the baseline of a refused video; their retries clicked nothing, waited on
        # a project grid that had grown since, and failed in 4 s with "multiple unexpected candidates".
        review.approve_plan(self.project, self.store, 0)
        job = self.jobs("film_reference")[0]
        cfg = {**generation.load_config("film.json"), "image_provider": "flow", "gpu_fallback": False}
        target = self.project.asset_dir(self.project.plan()["assets"][0], "v001") / "front.png"
        client = MagicMock()
        client.open_project.return_value = "https://flow.google.com/project/test"
        client.prepare.return_value = ["reference"]
        client.wait.side_effect = generation.flow_browser.Lost("Flow removed or refused the generation: Đã xoá video")
        with (patch.object(generation, "load_config", return_value=cfg),
              patch.object(generation.flow_browser, "connection", return_value=nullcontext(client))):
            with self.assertRaisesRegex(ValueError, "GPU fallback is off: Flow removed or refused"):
                generation.render(self.project, job, Context(self.store, job), target, target.with_suffix(".json"),
                                  "Portrait", phase="front")
        self.assertTrue(client.wait.call_args.kwargs["submitted"])
        front = self.store.get(job.id).checkpoint["front"]
        self.assertNotIn("flow_before", front)
        self.assertNotIn("stage", front)

    def test_speech_direction_names_the_speaker_and_line_length(self):
        names = {"vuong": "Vương Trạch Vinh"}
        said = generation.speech_direction({"dialogue": "Cảm ơn.", "speaker": "vuong"}, names, 1.73)
        self.assertIn('Vương Trạch Vinh speaks one short line in Vietnamese: "Cảm ơn."', said)
        self.assertIn("from the first frame, for about 1.7 s", said)
        # 004/005: a view from Vương's eyes shows only Trịnh, and Flow moved Trịnh's lips.
        pov = generation.speech_direction({"dialogue": "Cảm ơn.", "speaker": "vuong", "assets": ["trinh"]}, names, 1.7)
        self.assertTrue(pov.startswith("Vương Trạch Vinh is not in this shot. Everyone on screen keeps their mouth closed"))
        self.assertNotIn("heard", pov)
        self.assertNotIn("lips", pov)
        on_camera = {"dialogue": "Cảm ơn.", "speaker": "vuong", "assets": ["vuong", "trinh"]}
        self.assertIn("lips and jaw move", generation.speech_direction(on_camera, names, 1.7))
        for spec in ({"dialogue": "Ba năm trôi qua."}, {"dialogue": "", "speaker": "vuong"}):  # narration, silence
            self.assertTrue(generation.speech_direction(spec, names, 2).startswith("No one speaks on camera; mouths stay closed."))
        self.assertIn("subtitles, captions or any on-screen text", said)

    def test_a_thought_keeps_the_mouth_closed_and_is_not_quoted(self):
        # 005/009 and 005/010: thoughts were animated as speech, and 010 got the quoted line burned in as a subtitle.
        names = {"vuong": "Vương Trạch Vinh"}
        thought = {"dialogue": "Từ hôm nay, phải tìm ra bí mật.", "speaker": "vuong", "assets": ["vuong"], "delivery": "thought"}
        said = generation.speech_direction(thought, names, 2.5)
        self.assertIn("mouth stays closed and his lips do not move", said)
        self.assertNotIn("Từ hôm nay", said)
        # 003/001: "his inner voice is heard over the shot" made Flow add a Vietnamese voice-over of its own.
        self.assertNotIn("heard", said)
        self.assertIn("no voice-over, no narration, no inner monologue", said)
        # A retake's choice wins over the spec, both ways.
        self.assertIn("lips and jaw move", generation.speech_direction(thought, names, 2.5, "speech"))
        spoken = {**thought, "delivery": "speech"}
        self.assertIn("lips do not move", generation.speech_direction(spoken, names, 2.5, "thought"))
        # 0004 007/004: given the Mandarin line as an inner voice, Flow lip-synced it. A thought gets no words at all.
        voiced = generation.speech_direction({**thought, "dialogue_zh": "从今天起，我要找出秘密。"}, names, 2.5)
        self.assertNotIn("从今天起", voiced)
        self.assertIn("lips do not move", voiced)
        self.assertIn("no voice-over, no narration, no inner monologue", voiced)
        self.assertNotIn("Từ hôm nay", voiced)
        away = generation.speech_direction({**thought, "assets": ["trinh"], "dialogue_zh": "从今天起。"}, names, 2.5)
        self.assertIn("is not in this shot; Vương Trạch Vinh's voice is heard off camera, once, in Mandarin Chinese: 从今天起。", away)
        # A Mandarin line added on review to a shot planned without one.
        self.assertEqual(with_chinese(thought, {"dialogue_zh": "从今天起。"})["dialogue_zh"], "从今天起。")
        self.assertIs(with_chinese(thought, {}), thought)
        self.assertEqual(generation.context_block({"Country": "China", "Language": "Mandarin Chinese"}),
                         "Context:\n1. Country: China\n2. Language: Mandarin Chinese\n")
        self.assertEqual(generation.context_block({}), "")

    def test_a_spoken_line_is_said_in_mandarin_with_effects_and_no_music(self):
        names = {"vuong": "Vương Trạch Vinh"}
        spoken = {"dialogue": "Cảm ơn.", "speaker": "vuong", "assets": ["vuong"], "delivery": "speech", "dialogue_zh": "谢谢。"}
        said = generation.speech_direction(spoken, names, 1.2)
        self.assertIn('says this one line aloud in Mandarin Chinese, starting within the first second: "谢谢。"', said)
        self.assertNotIn("Cảm ơn", said)
        self.assertIn("Natural ambient sound and sound effects", said)
        self.assertIn("No music. No subtitles", said)
        self.assertIn('says this one line aloud in Cantonese', generation.speech_direction(spoken, names, 1.2, None, "Cantonese"))
        silent = generation.speech_direction({"dialogue": ""}, names, 0)
        self.assertIn("Any voice in this clip speaks Mandarin Chinese.", silent)
        self.assertIn("The clip has no voice at all: no dialogue, no voice-over, no narration, no inner monologue. "
                      "Natural ambient sound", silent)

    def test_flows_sound_stays_under_our_voice_from_its_chinese_line(self):
        from tellio.adapters.ffmpeg import FFMPEG, duration, sound_spans
        clip, voice, out = (self.root / name for name in ("clip.mp4", "voice.wav", "out.mp4"))
        # Flow's clip: 4 s, quiet low rumble (ambience), and a 1 kHz "line" from 1.0 s to 2.5 s.
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=320x180:d=4:r=24",
                        "-f", "lavfi", "-i", "sine=f=60:d=4", "-f", "lavfi", "-i", "sine=f=1000:d=1.5",
                        "-filter_complex", "[1:a]volume=0.3[r];[2:a]adelay=1000:all=1[l];[r][l]amix=inputs=2:normalize=0[a]",
                        "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", "-t", "4", str(clip)], check=True)
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=1.2", str(voice)], check=True)
        spans = sound_spans(clip, assembly.VOICE_BAND)
        self.assertAlmostEqual(spans[0][0], 1.0, delta=0.15)
        self.assertAlmostEqual(spans[-1][1], 2.5, delta=0.15)
        spec = {"dialogue": "Cảm ơn.", "dialogue_zh": "谢谢。", "delivery": "speech", "seconds": 4}
        mix, speech = assembly.take_mix(clip, spec, None, 4, 1.2, {"original_audio": {"bed_db": 0, "duck_db": -14}})
        self.assertAlmostEqual(mix["offset"], 1.0, delta=0.15)       # our voice starts with Flow's line
        self.assertLessEqual(mix["duck"][0], mix["offset"])
        self.assertGreaterEqual(mix["duck"][1], speech[1])           # the bed stays low until Flow's line ends
        assembly.normalize(clip, voice, out, 4, 320, 180, 24, mix)
        self.assertAlmostEqual(duration(out), 4, delta=0.1)
        self.assertIn("Audio:", assembly.info(out))
        # A thought Flow voices in Mandarin is placed the same way.
        mix, speech = assembly.take_mix(clip, {**spec, "delivery": "thought"}, None, 4, 1.2, {})
        self.assertAlmostEqual(mix["offset"], 1.0, delta=0.15)
        # A line with no Mandarin: no Flow line is looked for; the voice starts at 0 and the bed dips under it.
        mix, speech = assembly.take_mix(clip, {**spec, "delivery": "thought", "dialogue_zh": ""}, None, 4, 1.2, {})
        self.assertEqual((mix["offset"], speech), (0.0, None))
        self.assertEqual(mix["duck"], (-0.1, 1.3))

    def test_a_plan_must_say_whether_a_line_is_spoken_or_thought(self):
        plan = draft()
        for item in plan["scenes"][0]["shots"]:
            item["dialogue"] = "Một lời kể."
        shot = plan["scenes"][0]["shots"][0]
        shot.update(dialogue="Cảm ơn.", speaker="actor")
        with self.assertRaisesRegex(ValueError, "001/001: set delivery"):
            planning.validate(plan)
        for delivery in ("thought", "speech"):   # Flow says it in Mandarin, aloud or as the thought's voice-over
            shot["delivery"] = delivery
            with self.assertRaisesRegex(ValueError, "needs dialogue_zh"):
                planning.validate(plan)
        shot["dialogue_zh"] = "谢谢。"
        planning.validate(plan)
        shot["delivery"] = "thought"
        planning.validate(plan)
        shot["delivery"] = "whisper"
        self.assertRaises(ValueError, planning.validate, plan)
        del shot["speaker"], shot["delivery"]   # narration needs no delivery
        planning.validate(plan)

    def test_a_shot_motion_is_definite_with_whole_second_beats_and_a_small_cast(self):
        plan = draft()
        for item in plan["scenes"][0]["shots"]:
            item["dialogue"] = "Một lời kể."
        shot = plan["scenes"][0]["shots"][0]
        shot["seconds"] = seconds = 6
        shot["motion"] = "He maybe turns away."
        with self.assertRaisesRegex(ValueError, 'remove "maybe"'):
            planning.validate(plan)
        shot["motion"] = f"0–2.5 s: wide shot; he turns. 2.5–{seconds} s: close-up; he frowns."
        with self.assertRaisesRegex(ValueError, "whole seconds"):
            planning.validate(plan)
        shot["motion"] = f"0–2 s: wide shot; he turns. 3–{seconds} s: close-up; he frowns."
        with self.assertRaisesRegex(ValueError, "without gaps"):
            planning.validate(plan)
        shot["motion"] = f"0–2 s: wide shot; he turns. 2–{seconds} s: close-up; he frowns."
        planning.validate(plan)
        extras = [{"id": f"extra-{i}", "category": "characters", "prompt": f"Person {i}. Face: round. Clothing: coat."}
                  for i in range(4)]
        plan["assets"] += extras
        shot["assets"] = [*shot["assets"], *(e["id"] for e in extras)]
        with self.assertRaisesRegex(ValueError, "at most 4 named characters"):
            planning.validate(plan)

    def test_a_new_character_is_described_in_labelled_sections(self):
        plan = draft()
        for item in plan["scenes"][0]["shots"]:
            item["dialogue"] = "Một lời kể."
        plan["assets"][0]["prompt"] = "A man in a grey coat."
        with self.assertRaisesRegex(ValueError, "missing Face:, Clothing:"):
            planning.validate(plan)
        legacy_validate(plan)   # older plans keep their descriptions
        planning.validate(plan, known={"actor"})   # a series character from an earlier episode is reused as is
        series = {"actor": {**plan["assets"][0]}}
        with patch.object(planning, "series_assets", lambda project: series):
            planning.check(self.project, plan)
            plan["assets"][0]["prompt"] += " Now older."
            # Never approved and in no other episode: this episode may still redesign it, keeping its id
            # (Lý Khai Lâm, quan-than 0005, a twin of an earlier boss until he got a signature look).
            planning.check(self.project, plan)
            other = self.project.series / "episodes" / "0099" / "plans" / "v001" / "episode.json"
            other.parent.mkdir(parents=True)
            save(other, {"assets": [{"id": "actor"}]})
            with self.assertRaisesRegex(ValueError, "Series asset actor changed"):
                planning.check(self.project, plan)   # another episode uses it
            other.unlink()
            approved = self.project.asset_dir(plan["assets"][0], "v001").parent / "approved.json"
            approved.parent.mkdir(parents=True, exist_ok=True)
            save(approved, {})
            with self.assertRaisesRegex(ValueError, "Series asset actor changed"):
                planning.check(self.project, plan)   # approved once: fixed

    def test_new_screenplay_requires_voice_in_every_shot(self):
        plan = draft()
        with self.assertRaisesRegex(ValueError, "each shot must contain speaking, thinking, or narration"):
            planning.validate(plan)
        for shot in plan["scenes"][0]["shots"]:
            shot["dialogue"] = "Một lời kể."
        planning.validate(plan)

    def test_flow_admission_does_not_require_gpu(self):
        cfg = {**generation.load_config("film.json"), "video_provider": "flow"}
        load_kinds(["film_clip"])
        handler = HANDLERS["film_clip"]({"peak": {"vram_gb": 14.5}})
        job = Job(1, "film_clip", {})
        with patch("tellio.film.handler.load_config", return_value=cfg):
            self.assertEqual(handler.required_peak(job), {"flow_browser": 1})
            self.assertIsNone(handler.can_start(job))
            job.checkpoint["provider"] = "local"
            self.assertEqual(handler.required_peak(job), {"vram_gb": 14.5})
            job.checkpoint = {"input_hash": "legacy"}
            self.assertEqual(handler.required_peak(job), {"vram_gb": 14.5})

    def test_character_reference_admission_tracks_flow_and_local_phases(self):
        load_kinds(["film_reference"])
        handler = HANDLERS["film_reference"]({"peak": {"vram_gb": 13}})
        job = Job(1, "film_reference", {"voice": "cdwhy"})
        cfg = {**generation.load_config("film.json"), "image_provider": "flow"}
        with patch("tellio.film.handler.load_config", return_value=cfg):
            self.assertEqual(handler.required_peak(job), {"flow_browser": 1})
            job.checkpoint["front"] = {"stage": "copied", "provider": "flow"}
            job.checkpoint["profile"] = {"stage": "fallback", "provider": "local"}
            self.assertEqual(handler.required_peak(job), {"flow_browser": 1, "vram_gb": 13})
            job.checkpoint["profile"]["stage"] = "copied"
            self.assertEqual(handler.required_peak(job), {"flow_browser": 1})
            job.payload["visual_source"] = "v001"
            self.assertEqual(handler.required_peak(job), {})

    def test_an_approved_reference_reused_by_a_new_episode_does_not_wait_for_flow(self):
        p = self.project
        review.approve_plan(p, self.store, 0)
        job = self.jobs("film_reference")[0]
        load_kinds(["film_reference"])
        handler = HANDLERS["film_reference"]({"peak": {"vram_gb": 13}})
        cfg = {**generation.load_config("film.json"), "image_provider": "flow"}
        with patch("tellio.film.handler.load_config", return_value=cfg), \
                patch.object(Project, "from_payload", lambda payload: p):
            self.assertEqual(handler.required_peak(job), {"flow_browser": 1}, "a new character is drawn in Flow")
            asset = p.plan()["assets"][0]
            self.complete_reference(job, asset)
            directory = p.asset_dir(asset, job.payload["version"])
            save(directory / "manifest.json", read(directory / "front.json"))   # as a reference job leaves it
            review.review_asset(p, self.store, "actor", 1, "approve")
            self.assertEqual(handler.required_peak(job), {}, "approved: the job only records the pictures")

    def test_plan_revision_blocks_stale_screenplay_approval(self):
        changed = draft()
        changed["scenes"][0]["shots"][0]["dialogue"] = "A revised line"
        with patch.object(planning, "validate", legacy_validate):
            job_id = planning.submit(self.store, "story", "0001", changed, self.project.root, revision="v002")
        with self.assertRaises(ValueError):
            review.approve_plan(self.project, self.store, 0)
        with patch.object(planning, "ROOT", self.root), patch.object(planning, "validate", legacy_validate):
            planning.build(self.project, "v002")
        self.store.claim(job_id)
        self.store.finish(job_id, Done())
        self.assertEqual(self.project.selection("001", "001")["version"], "v002")
        self.assertEqual(self.project.spec("001", "001", "v002")["dialogue"], "A revised line")
        with self.assertRaises(ValueError):
            review.approve_plan(self.project, self.store, 0)
        review.approve_plan(self.project, self.store, 1)
        self.assertEqual(len(self.jobs("film_reference")), 1)

    def test_narrator_voice_review_and_legacy_jobs(self):
        p = self.project
        changed = draft()
        for shot in changed["scenes"][0]["shots"][:2]:
            shot["dialogue"] = "Một lời kể."
        with patch.object(planning, "validate", legacy_validate):
            job_id = planning.submit(self.store, "story", "0001", changed, p.root, revision="v002")
        with patch.object(planning, "ROOT", self.root), patch.object(planning, "validate", legacy_validate):
            planning.build(p, "v002")
        self.store.claim(job_id)
        self.store.finish(job_id, Done())
        review.approve_plan(p, self.store, 1)
        self.complete_reference(self.jobs("film_reference")[0], p.plan()["assets"][0])
        review.review_asset(p, self.store, "actor", 2, "approve")
        narrator = next(a for a in review_assets(p.plan()) if a["id"] == "narrator")
        sample = self.jobs("film_voice")[0]
        self.assertEqual(sample.payload["asset"], "narrator")
        self.assertEqual({j.payload["shot"] for j in self.jobs("film_keyframe")}, {"003", "004"})
        legacy = review.enqueue(self.store, "film_voice", review.shot_payload(p, "001", "001", p.selection("001", "001")))
        target = p.asset_dir(narrator, sample.payload["version"]) / "voice.wav"

        def generate_sample(*args):
            target.parent.mkdir(parents=True, exist_ok=True)
            ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "1", str(target))

        with patch.object(generation.gpu, "run_module", side_effect=generate_sample) as worker:
            generation.voice(p, sample, Context(self.store, sample))
            generation.voice(p, self.store.get(sample.id), Context(self.store, self.store.get(sample.id)))
            worker.assert_called_once()
        self.store.claim(sample.id)
        self.store.finish(sample.id, Done())
        review.approve_assets(p, self.store, 3, ["narrator"])
        self.assertTrue(p.state()["assets"]["narrator"]["approved"])
        self.assertEqual(len(self.jobs("film_keyframe")), 4)
        legacy_job = next(j for j in self.jobs("film_voice") if j.payload.get("shot") == "001")
        self.assertEqual(legacy_job.id, legacy)
        new_voice = next(j for j in self.jobs("film_voice") if j.payload.get("shot") == "002")
        self.assertEqual(new_voice.payload["voice"], sample.payload["voice"])
        self.assertEqual(new_voice.depends_on, [sample.id])
        # A line a little longer than its planned shot is sped up to it by the voice job.
        planned = p.spec("001", "002", new_voice.payload["version"])["seconds"]
        line = p.audio(new_voice.payload)

        def long_line(*args):
            line.parent.mkdir(parents=True, exist_ok=True)
            ffmpeg("-f", "lavfi", "-i", "sine=frequency=300:sample_rate=24000", "-t", str(planned * 1.1), str(line))

        with patch.object(generation.gpu, "run_module", side_effect=long_line):
            generation.voice(p, new_voice, Context(self.store, new_voice))
        made = read(line.with_suffix(".json"))
        self.assertLessEqual(made["duration"], planned)
        self.assertGreater(made["speed"], 1.05)
        frame = next(j for j in self.jobs("film_keyframe") if j.payload["shot"] == "001")
        self.complete(legacy_job, p.audio(legacy_job.payload), duration=1)
        self.complete(frame, p.keyframe(frame.payload))
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])
        old_check = self.complete_take("001")
        old_clip = self.store.get(old_check.depends_on[0])
        review.review_take(p, self.store, "001", "001", 1, "approve")
        before = p.selection("001", "001")
        review.revise_narration_audio(p, self.store, "001", "001", 2, "Một lời kể đầy đủ hơn.")
        after = p.selection("001", "001")
        for field in ("version", "keyframe", "take", "still_approved"):
            self.assertEqual(before[field], after[field])
        self.assertIsNone(after["take_approved"])
        self.assertEqual(len(self.jobs("film_clip")), 1)
        voice = next(j for j in self.jobs("film_voice") if j.payload.get("audio_revision"))
        check = next(j for j in self.jobs("film_check") if j.payload.get("audio_revision"))
        self.assertEqual(check.depends_on, [old_clip.id, voice.id])
        self.assertNotEqual(p.check_dir(check.payload), p.check_dir(old_check.payload))

    def test_thought_revision_reuses_visual_jobs_and_character_voice(self):
        self.prepare()
        p = self.project
        review.revise_still(p, self.store, "001", "001", 0, "He is thinking",
                            {"speaker": "actor", "dialogue": "Một ý nghĩ.", "delivery": "thought"})
        voice = next(j for j in self.jobs("film_voice") if j.payload["shot"] == "001" and j.payload["version"] == "v002")
        frame = next(j for j in self.jobs("film_keyframe") if j.payload["shot"] == "001" and j.payload["version"] == "v002")
        self.complete(voice, p.audio(voice.payload), duration=1)
        self.complete(frame, p.keyframe(frame.payload))
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 1, "verdict": "approve"}])
        before = p.selection("001", "001")
        clip = self.jobs("film_clip")[0]
        old_check = self.jobs("film_check")[0]
        review.revise_thought_audio(p, self.store, "001", "001", 2, "Một ý nghĩ mới.", "一个新的想法。")
        after = p.selection("001", "001")
        for field in ("version", "keyframe", "take", "still_approved"):
            self.assertEqual(before[field], after[field])
        self.assertEqual(len(self.jobs("film_clip")), 1)
        new_voice = next(j for j in self.jobs("film_voice") if j.payload.get("audio_revision"))
        new_check = next(j for j in self.jobs("film_check") if j.payload.get("audio_revision"))
        self.assertEqual(new_voice.payload["voice"], voice.payload["voice"])
        self.assertEqual(new_check.depends_on, [clip.id, new_voice.id])
        self.assertNotEqual(p.check_dir(new_check.payload), p.check_dir(old_check.payload))
        effective = with_audio_line(p.spec("001", "001", after["version"]), after)
        self.assertEqual((effective["speaker"], effective["dialogue"], effective["dialogue_zh"]),
                         ("actor", "Một ý nghĩ mới.", "一个新的想法。"))
        with self.assertRaisesRegex(ValueError, "Narration-only"):
            review.revise_narration_audio(p, self.store, "001", "001", after["revision"], "Lời kể.")
        review.edit_screenplay_shot(p, self.store, "001", "001", after["revision"],
                                    {"dialogue": "Mình phải nghĩ kỹ.", "dialogue_zh": "我得仔细想想。"})
        edited = p.selection("001", "001")
        for field in ("version", "keyframe", "take", "still_approved"):
            self.assertEqual(after[field], edited[field])
        self.assertEqual(edited["audio_revision"], "v002")
        self.assertEqual(len(self.jobs("film_clip")), 1)

    def test_a_continuing_shot_waits_for_and_attaches_the_previous_picture(self):
        # 21 Dec: Vương's bandage vanished between shots: each picture was drawn knowing nothing of the one before.
        p = self.project
        review.approve_plan(p, self.store, 0)
        self.complete_reference(self.jobs("film_reference")[0], p.plan()["assets"][0])
        review.review_asset(p, self.store, "actor", 1, "approve")
        load_kinds(["film_keyframe"])
        handler = HANDLERS["film_keyframe"]({"peak": {}})
        self.enterContext(patch.object(film_project, "ROOT", self.root))   # the handler opens the job's project
        frames = {j.payload["shot"]: j for j in self.jobs("film_keyframe")}
        self.assertIsNone(handler.can_start(frames["001"]))                       # the first shot of a scene
        self.assertIn("picture of 001/001 to be approved", handler.can_start(frames["002"]))
        for job in self.jobs("film_voice"):
            self.complete(job, p.audio(job.payload), duration=1)
        self.complete(frames["001"], p.keyframe(frames["001"].payload))
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])
        self.assertIsNone(handler.can_start(frames["002"]))
        seen = {}

        def render(project, job, ctx, target, manifest, prompt, refs, *args, **kwargs):
            seen.update(prompt=prompt, refs=refs)

        with patch.object(generation, "render", side_effect=render):
            generation.keyframe(p, frames["002"], Context(self.store, frames["002"]))
        self.assertIn("Image 2 — the previous shot (001/001): this shot continues it", seen["prompt"])
        self.assertEqual(seen["refs"][-1], p.keyframe(frames["001"].payload))
        # The video prompt says it carries on; a shot set to a new moment says so instead.
        self.assertIn("continues straight on from shot 001/001.",
                      generation.shot_context(p, "001", p.spec("001", "002", "v001")))
        self.assertIsNone(generation.continued_shot(p, "001", {"id": "003", "continues_from": None}))
        self.assertEqual(generation.continued_shot(p, "001", {"id": "004", "continues_from": "001/001"}), ("001", "001"))
        rev = p.selection("001", "003")["revision"]
        review.revise_still(p, self.store, "001", "003", rev, "A flashback", {"continues_from": ""})
        spec = p.spec("001", "003", p.selection("001", "003")["version"])
        self.assertIsNone(spec["continues_from"])
        self.assertIn("starts a new moment", generation.shot_context(p, "001", spec))
        with self.assertRaisesRegex(ValueError, "earlier shot"):
            review.revise_still(p, self.store, "001", "002", p.selection("001", "002")["revision"], "x",
                                {"continues_from": "001/004"})
        # Full-body pictures give way so Flow still gets at most four images.
        body = {"path": "a/body.png"}
        self.assertEqual(generation.with_room([{"path": "f.png"}] * 3 + [body], {"path": "k.png"}), [{"path": "f.png"}] * 3)
        self.assertEqual(generation.with_room([{"path": "f.png"}, body], {"path": "k.png"}), [{"path": "f.png"}, body])

    def test_a_still_change_can_link_an_earlier_shot_whose_picture_goes_to_flow(self):
        # 22 Dec: the reviewer wants to point a shot at an earlier one (same room, light) while regenerating it.
        p = self.project
        review.approve_plan(p, self.store, 0)
        self.complete_reference(self.jobs("film_reference")[0], p.plan()["assets"][0])
        review.review_asset(p, self.store, "actor", 1, "approve")
        self.enterContext(patch.object(film_project, "ROOT", self.root))
        frames = {j.payload["shot"]: j for j in self.jobs("film_keyframe")}
        for job in self.jobs("film_voice"):
            self.complete(job, p.audio(job.payload), duration=1)
        for shot in ("001", "003"):
            self.complete(frames[shot], p.keyframe(frames[shot].payload))
        review.review_stills(p, self.store, "001", [{"shot": "001", "expected_revision": 0, "verdict": "approve"}])
        rev = p.selection("001", "003")["revision"]
        with self.assertRaisesRegex(ValueError, "earlier shot"):
            review.review_stills(p, self.store, "001", [{"shot": "003", "expected_revision": rev, "verdict": "reject",
                                                         "continues_from": "001/004"}])
        with self.assertRaisesRegex(ValueError, "Regenerate"):
            review.review_stills(p, self.store, "001", [{"shot": "003", "expected_revision": rev, "verdict": "approve",
                                                         "continues_from": "001/001"}])
        # A link alone is a change: no text needed. Shot 003 otherwise continues 001/002.
        review.review_stills(p, self.store, "001", [{"shot": "003", "expected_revision": rev, "verdict": "reject",
                                                     "continues_from": "001/001"}])
        sel = p.selection("001", "003")
        self.assertEqual((sel["continues_from"], sel["keyframe"]), ("001/001", "k002"))
        plan = p.current_plan()
        self.assertEqual(plan["scenes"][0]["shots"][2]["continues_from"], "001/001")
        frame = next(j for j in self.jobs("film_keyframe") if j.payload["shot"] == "003" and j.payload["keyframe"] == "k002")
        seen = {}

        def render(project, job, ctx, target, manifest, prompt, refs, *args, **kwargs):
            seen.update(prompt=prompt, refs=refs)

        with patch.object(generation, "render", side_effect=render):
            generation.keyframe(p, frame, Context(self.store, frame))
        self.assertIn("the previous shot (001/001): this shot continues it", seen["prompt"])
        self.assertEqual(seen["refs"][-1], p.keyframe(frames["001"].payload))
        # A screenplay edit keeps the link: the new version carries it, and the override goes.
        review.edit_screenplay_shot(p, self.store, "001", "003", p.selection("001", "003")["revision"],
                                    {"still": "Redrawn", "dialogue": "Một lời kể."})
        sel = p.selection("001", "003")
        self.assertNotIn("continues_from", sel)
        self.assertEqual(p.spec("001", "003", sel["version"])["continues_from"], "001/001")
        # A new storyboard version says its own continuity again.
        review.revise_still(p, self.store, "001", "003", p.selection("001", "003")["revision"], "Redo", {"continues_from": ""})
        self.assertNotIn("continues_from", p.selection("001", "003"))

    def test_plan_continuity_must_name_an_earlier_shot(self):
        plan = draft()
        for item in plan["scenes"][0]["shots"]:
            item["dialogue"] = "Một lời kể."
        plan["scenes"][0]["shots"][1]["continues_from"] = "001/004"
        with self.assertRaisesRegex(ValueError, "continues_from"):
            planning.validate(plan)
        plan["scenes"][0]["shots"][1]["continues_from"] = "001/001"
        plan["scenes"][0]["shots"][2]["continues_from"] = None
        planning.validate(plan)

    def test_video_prompt_says_where_the_shot_sits_and_who_is_who(self):
        # 21 Dec: "Vương gently separates them" reached Flow with nothing saying who "them" were or who Vương was.
        p = self.project
        context = generation.shot_context(p, "001", p.spec("001", "002", "v001"))
        self.assertIn('Scene "Scene", shot 2 of 4.', context)
        self.assertIn("continues straight on from shot 001/001.", context)
        self.assertNotIn("Slow pan", context)
        self.assertIn("Use only the actions and visual effects specified for this shot", context)
        self.assertIn("The first frame is the attached image; do not change", context)
        self.assertNotIn("Portrait", context)   # Veo guide: animating a picture, describe the motion only
        self.assertIn("People: actor is the man.", context)
        first = generation.shot_context(p, "001", p.spec("001", "001", "v001"))
        self.assertIn("starts a new moment", first)
        self.assertEqual(generation.character_look({"prompt": "A fictional 27-year-old clerk, blue shirt. Neutral."}),
                         "27-year-old clerk, blue shirt")

    def test_a_new_screenplay_keeps_party_and_state_out_of_what_flow_sees(self):
        # 22 Dec: Flow deleted 002/002's video four times while its prompt said "Secretary-General of the provincial Party
        # committee" and its Mandarin line "我是省委的"; without them it was made at once. Names are fine.
        plan = draft()
        shot = plan["scenes"][0]["shots"][0]
        shot.update(speaker="actor", delivery="speech", dialogue="Tôi ở Tỉnh ủy. Lý Đinh Sơn có đó không?",
                    dialogue_zh="我是省委的。李丁山在吗？")
        with self.assertRaisesRegex(ValueError, r'dialogue_zh mentions "省委".*Vietnamese dialogue keeps it'):
            planning.flow_safe(plan)
        shot["dialogue_zh"] = "宋主席打来的。李丁山在吗？"   # a name, and 主席, are fine
        planning.flow_safe(plan)
        shot["motion"] = "Secretary-General Tống lifts the phone."
        with self.assertRaisesRegex(ValueError, r'motion mentions "Secretary-General"'):
            planning.flow_safe(plan)
        shot["motion"] = "Tống lifts the phone at the birthday party."
        planning.flow_safe(plan)
        plan["scenes"][0]["title"] = "The call from the provincial committee"
        with self.assertRaisesRegex(ValueError, r'Scene 001: title mentions "provincial committee"'):
            planning.flow_safe(plan)
        plan["scenes"][0]["title"] = "The call"
        official = {"id": "tong", "name": "Tống", "category": "characters",
                    "prompt": "A 46-year-old man, Secretary-General of the provincial Party committee. Face: lean."}
        plan["assets"].append(official)
        with self.assertRaisesRegex(ValueError, "Asset tong: prompt mentions"):
            planning.flow_safe(plan)
        planning.flow_safe(plan, known={"tong"})   # a series asset is reused word for word, as Flow already drew it
        # Editing a shot on the review page never runs this: shots Flow already accepted stay editable.
        planning.validate_shot({**shot, "dialogue_zh": "我是省委的。"}, 1, {"actor", "tong", "room"}, {"actor"}, set())

    def test_every_listed_character_is_placed_in_the_still(self):
        # quan-than 0005 005/002-004: Lý Đinh Sơn was in assets of a dinner for three but the still placed only the
        # other two men, as a "two-shot", and Flow left him out.
        names = {"ha": "Hạ Tưởng (2010)", "son": "Lý Đinh Sơn", "lam": "Lý Khai Lâm", "room": ""}
        shot = {"id": "002", "seconds": 6, "assets": ["ha", "lam", "son", "room"], "dialogue": "Uống đi.",
                "motion": "0–6 s: Lý Khai Lâm raises his glass.",
                "still": "Camera: side-on medium two-shot.\n- Hạ Tưởng: left.\n- Lý Khai Lâm: right."}
        with self.assertRaisesRegex(ValueError, "Shot 5/002: the still never names Lý Đinh Sơn"):
            planning.validate_shot(shot, 5, set(names), names, set())
        shot["still"] += "\n- Lý Đinh Sơn: far centre, behind the table."
        with self.assertRaisesRegex(ValueError, '3 characters in a "two-shot"'):
            planning.validate_shot(shot, 5, set(names), names, set())
        shot["still"] = shot["still"].replace("two-shot", "three-shot")
        planning.validate_shot(shot, 5, set(names), names, set())   # "Hạ Tưởng (2010)" is named as Hạ Tưởng
        legacy = {**shot, "still": "Camera: wide two-shot."}
        planning.validate_shot(legacy, 5, set(names), set(names) - {"room"}, set())   # old plans: ids only, no check
        planning.validate_shot(legacy, 5, set(names), names, set(), require_voice=False)

    def test_a_new_screenplay_keeps_sexual_insults_and_shown_blows_out_of_what_flow_sees(self):
        # 22 Dec: Flow deleted a slap and refused "流氓，偷看我睡觉！"; the Vietnamese line keeps the insult for dubbing.
        plan = draft()
        shot = plan["scenes"][0]["shots"][0]
        shot.update(speaker="actor", delivery="speech", dialogue="Đồ lưu manh, dám nhìn trộm tôi ngủ!",
                    dialogue_zh="流氓，偷看我睡觉！")
        with self.assertRaisesRegex(ValueError, r'dialogue_zh has "流氓", a sexual insult.*Vietnamese dialogue keeps it'):
            planning.flow_safe(plan)
        shot["dialogue_zh"] = "你干什么！出去！"
        planning.flow_safe(plan)
        shot.update(delivery="thought", dialogue_zh="被骂色狼就冤了。")   # a thought is never said on camera
        planning.flow_safe(plan)
        shot["motion"] = "3–6 s: she slaps his cheek."
        with self.assertRaisesRegex(ValueError, r'motion has "slaps"'):
            planning.flow_safe(plan)
        shot["motion"] = "3–6 s: her hand comes up fast; a sharp sound; his head snaps aside."
        planning.flow_safe(plan)

    def test_still_rejection_adds_missing_reference_with_identified_prompt(self):
        p = self.project
        changed = draft()
        changed["assets"].append({"id": "boss", "name": "Director", "category": "characters",
                                  "prompt": "Older man in a gray jacket."})
        with patch.object(planning, "validate", legacy_validate):
            plan_job = planning.submit(self.store, "story", "0001", changed, p.root, revision="v002")
        with patch.object(planning, "ROOT", self.root), patch.object(planning, "validate", legacy_validate):
            planning.build(p, "v002")
        self.store.claim(plan_job)
        self.store.finish(plan_job, Done())
        review.approve_plan(p, self.store, 1)
        for job in self.jobs("film_reference"):
            asset = next(a for a in p.plan()["assets"] if a["id"] == job.payload["asset"])
            self.complete_reference(job, asset)
        review.approve_assets(p, self.store, 2, ["actor", "boss"], {"actor": "Mai Anh"})
        self.assertEqual(p.state()["assets"]["actor"]["voice"], "Mai Anh")
        original = self.jobs("film_keyframe")[0]
        self.complete(original, p.keyframe(original.payload))
        correction = {"shot": "001", "expected_revision": 0, "verdict": "reject", "feedback": "Keep the director in gray.",
                      "reference_assets": ["actor", "boss"]}
        review.review_stills(p, self.store, "001", [correction])
        review.review_stills(p, self.store, "001", [correction])
        revised = self.jobs("film_keyframe")[-1]
        self.assertEqual(revised.payload["keyframe"], "k002")
        self.assertEqual(len(revised.payload["references"]), 2)
        self.assertIn(self.jobs("film_reference")[1].id, revised.depends_on)
        self.assertEqual(len(self.jobs("film_voice")), 4)
        self.assertEqual(p.selection("001", "001")["reference_assets"], ["actor", "boss"])
        prompt = generation.storyboard_prompt(p, p.spec("001", "001", "v002"), revised.payload["references"], correction["feedback"])
        self.assertIn("Image 1 — actor", prompt)
        self.assertIn("Image 2 — Director", prompt)
        self.assertIn("gray jacket", prompt)
        self.assertIn(correction["feedback"], prompt)
        self.assertNotIn("Context:", prompt)   # a film without context.json states none
        save(p.series / "context.json", {"Country": "China", "Language": "Mandarin Chinese"})
        prompt = generation.storyboard_prompt(p, p.spec("001", "001", "v002"), revised.payload["references"])
        self.assertIn("\nContext:\n1. Country: China\n2. Language: Mandarin Chinese\nShot:", prompt)
        with self.assertRaises(ValueError):
            review.review_stills(p, self.store, "001", [{**correction, "reference_assets": ["actor"]}])

    def test_shot_effects_are_not_inherited_from_global_style(self):
        self.prepare()
        p = self.project
        plan = p.plan()
        plan["style"] = "Realistic drama, subtle supernatural aura effects visible only to the protagonist, natural daylight"
        spec = p.spec("001", "001", "v001")
        refs = self.jobs("film_keyframe")[0].payload["references"]
        with patch.object(p, "plan", return_value=plan):
            prompt = generation.storyboard_prompt(p, {**spec, "still": "A man in hospital, no aura"}, refs)
            self.assertIn("Realistic drama, natural daylight", prompt)
            self.assertIn("clear air and ordinary natural lighting", prompt)
            self.assertNotIn("aura", prompt)
            effect = generation.storyboard_prompt(p, {**spec, "still": "Faint white haze above his head"}, refs)
            self.assertIn("Faint white haze above his head", effect)
            self.assertNotIn("supernatural aura effects", effect)

    def test_reference_checkpoint_resume(self):
        review.approve_plan(self.project, self.store, 0)
        job = self.jobs("film_reference")[0]

        class FakeComfy:
            def __init__(self):
                self.prompts = 0

            def find(self, token):
                return None

            def post(self, route, data):
                if route == "prompt":
                    self.prompts += 1
                    return {"prompt_id": str(self.prompts)}
                return {}

            def wait(self, prompt_id, timeout):
                return {"filename": prompt_id + ".png"}

            def download(self, item, target):
                Image.new("RGB", (32, 32), "blue").save(target)

            def upload(self, path, prefix):
                return prefix + "/" + path.name

        client = FakeComfy()
        audio = self.project.asset_dir(self.project.plan()["assets"][0], "v001") / "voice.wav"

        def generate_sample(module, args, lock):
            target = audio.parent.parent / args[4] / "voice.wav"
            ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "1", str(target))

        cfg = {**generation.load_config("film.json"), "image_provider": "local"}
        with (patch.object(generation, "load_config", return_value=cfg),
              patch.object(generation.comfyui, "connection", return_value=nullcontext(client)),
              patch.object(generation.gpu, "run_module", side_effect=generate_sample) as sample):
            generation.reference(self.project, job, Context(self.store, job))
            self.assertEqual(client.prompts, 3)
            resumed = self.store.get(job.id)
            generation.reference(self.project, resumed, Context(self.store, resumed))
        self.assertEqual(client.prompts, 3)
        manifest = read(self.project.path(self.store.get(job.id).checkpoint["manifest"]))
        # 22 Dec: pictures only; the voice is picked on the page from its saved sample.
        self.assertEqual({Path(item["path"]).name for item in manifest["extras"]}, {"profile.png", "body.png"})
        self.assertEqual(sample.call_count, 0)
        self.store.claim(job.id)
        self.store.finish(job.id, Done())
        jobs = len(self.jobs("film_reference"))
        revision = self.project.state()["revision"]
        review.set_voice(self.project, self.store, "actor", "Thiện Minh")
        self.assertEqual(self.project.state()["revision"], revision)       # the open page can still approve
        selected = self.project.state()["assets"]["actor"]
        self.assertEqual((selected["voice"], selected["candidate_voice"]), ("Thiện Minh", job.payload["voice"]))
        self.assertEqual(len(self.jobs("film_reference")), jobs)          # no new candidate
        review.review_asset(self.project, self.store, "actor", revision, "approve")
        selected = self.project.state()["assets"]["actor"]
        self.assertTrue(selected["approved"])
        self.assertEqual(selected["voice"], "Thiện Minh")
        review.set_voice(self.project, self.store, "actor", job.payload["voice"])   # back: still approved
        selected = self.project.state()["assets"]["actor"]
        self.assertTrue(selected["approved"])
        self.assertNotIn("candidate_voice", selected)
        with self.assertRaisesRegex(ValueError, "Invalid character voice"):
            review.set_voice(self.project, self.store, "actor", "another voice")

    def test_character_review_precedes_screenplay_approval(self):
        p = self.project
        with p.lock():
            review.sync(p, self.store)
        job = self.jobs("film_reference")[0]
        asset = p.plan()["assets"][0]
        self.assertFalse(p.state()["approved"])
        self.assertFalse(self.jobs("film_keyframe"))
        self.complete_reference(job, asset)
        with self.assertRaisesRegex(ValueError, "Invalid character voice"):
            review.review_asset(p, self.store, "actor", 0, "approve", voice="another voice")
        # 22 Dec: a voice picked from its saved sample is approved as it is; no new candidate is needed.
        review.review_asset(p, self.store, "actor", 0, "approve", voice="Thanh Bình")
        assets = p.state()["assets"]
        self.assertEqual(assets["actor"]["voice"], "Thanh Bình")
        self.assertEqual(len(assets["actor"]["approved_media"]), 4)
        self.assertEqual(len(review.reference_images({"still": "Wide shot", "assets": ["actor"]}, assets)), 2)
        self.assertFalse(self.jobs("film_voice"))
        review.approve_plan(p, self.store, 1)
        self.assertEqual(len(self.jobs("film_keyframe")), 4)
        # An approved reference can still be regenerated: it needs approving again, and its saved approval goes.
        old = p.state()["assets"]["actor"]["version"]
        pointer = p.asset_dir(asset, old).parent / "approved.json"
        self.assertTrue(pointer.exists())
        with self.assertRaisesRegex(ValueError, "already approved"):
            review.review_asset(p, self.store, "actor", p.state()["revision"], "approve")
        review.review_asset(p, self.store, "actor", p.state()["revision"], "reject", "Rounder face")
        selected = p.state()["assets"]["actor"]
        self.assertFalse(selected["approved"])
        self.assertNotIn("approved_media", selected)
        self.assertNotEqual(selected["version"], old)
        self.assertFalse(pointer.exists())
        self.assertEqual(len(self.jobs("film_reference")), 2)   # the new candidate is queued

    def test_a_character_voice_change_revoices_its_lines_and_keeps_other_shots(self):
        p = self.project
        with p.lock():
            review.sync(p, self.store)
        asset = p.plan()["assets"][0]
        self.complete_reference(self.jobs("film_reference")[0], asset)
        review.review_asset(p, self.store, "actor", 0, "approve")
        review.approve_plan(p, self.store, 1)
        rev = p.selection("001", "001")["revision"]
        sel = p.selection("001", "001")
        sel["dialogue_zh"] = "旧的。"
        save(p.selection_path("001", "001"), sel)
        review.revise_still(p, self.store, "001", "001", rev, "He says it",
                            {"speaker": "actor", "dialogue": "Một câu nói.", "delivery": "speech"})
        spoken = p.selection("001", "001")["version"]
        old_voice = p.state()["assets"]["actor"]["voice"]
        keyframes = {j.id for j in self.jobs("film_keyframe")}
        jobs = len(self.jobs("film_reference"))
        # 22 Dec: a voice change is an audio-only revision; the still and Flow video stay.
        review.set_voice(p, self.store, "actor", "Thiện Minh")
        self.assertNotEqual(old_voice, "Thiện Minh")
        self.assertEqual(len(self.jobs("film_reference")), jobs)            # no new picture candidate
        sel = p.selection("001", "001")
        self.assertEqual((sel["version"], sel["audio_revision"]), (spoken, "v001"))   # same shot version
        voice = next(j for j in self.jobs("film_voice") if j.payload.get("shot") == "001"
                     and j.payload.get("audio_revision") == "v001")
        self.assertEqual(voice.payload["voice"], "Thiện Minh")
        self.assertNotIn("narration", voice.payload)                         # the same line, a new voice
        self.assertEqual(p.selection("001", "002")["version"], "v001")      # a shot without his line is untouched
        self.assertTrue(keyframes <= {j.id for j in self.jobs("film_keyframe")})

    def test_manual_alternative_keeps_review_gate(self):
        self.prepare()
        self.approve_stills()
        source = self.root / "alternative.mp4"
        ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64:r=24", "-t", "1", "-c:v", "libx264", str(source))
        job_id = import_take.adopt(self.project, self.store, "001", "001", source, "Example")
        job = self.store.get(job_id)
        self.assertEqual(job.status, "done")
        self.assertEqual(read(self.project.path(job.checkpoint["manifest"]))["provider"], "Example")
        self.assertIsNone(self.project.selection("001", "001")["take_approved"])
        self.assertEqual(self.jobs("film_check")[0].status, "pending")
        with self.assertRaisesRegex(ValueError, "waiting or failed"):
            import_take.adopt(self.project, self.store, "001", "001", source, "Example")

    def test_real_check_and_assembly(self):
        p = self.project
        self.prepare()
        self.approve_stills()
        for shot in ("001", "002", "003", "004"):
            job = next(j for j in self.jobs("film_check") if j.payload["shot"] == shot)
            directory = p.take_dir(job.payload)
            directory.mkdir(parents=True)
            clip = directory / "clip.mp4"
            ffmpeg("-f", "lavfi", "-i", "color=blue:s=64x64:r=24", "-t", "1", "-c:v", "libx264", str(clip))
            save(directory / "result.json", {"artifact": p.manifest(clip)})
            audio = p.audio(job.payload)
            ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "1", str(audio))
            save(audio.with_suffix(".json"), {"artifact": p.manifest(audio)})
            cfg = {"width": 64, "height": 64, "fps": 24, "export_width": 64, "export_height": 64}
            with patch.object(assembly, "load_config", return_value=cfg):
                assembly.check(p, job, Context(self.store, job))
            self.store.claim(job.id)
            self.store.finish(job.id, Done())
            review.review_take(p, self.store, "001", shot, 1, "approve")
        merge = self.jobs("film_merge")[0]
        with patch.object(assembly, "load_config", return_value=cfg):
            assembly.merge(p, merge, Context(self.store, merge))
        result = read(p.export_dir("v001") / "manifest.json")
        self.assertAlmostEqual(result["duration"], 4, delta=0.2)
        self.assertTrue(p.verify(result["artifact"]).is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
