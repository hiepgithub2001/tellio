"""The audiobook pipeline end to end in a temporary folder: raw text -> clean -> split -> voice -> join -> package,
then render-missing, join-book and the voice tools. A fake TTS stands in for VieNeu; ffmpeg is real.
Run: .venv/bin/python tests/test_media.py"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

from tellio.adapters import process, storage  # noqa: E402
from tellio.shared import arguments, join, package, render, render_missing, video, voice  # noqa: E402
from tellio.kinds.ytb_clip_upload import join_book  # noqa: E402

RAW = "Chương {n}: Khởi đầu\n\nHắn bước vào phòng.\n\n— Ngươi là ai? — Lão hỏi.\n\nTrời đã tối.\n"


class FakeTTS:
    """VieNeu's interface: a short tone with silence around it for each text."""
    sample_rate = 24000

    def __init__(self):
        self.added, self.batches = [], []

    def list_preset_voices(self):
        return [("Thanh Bình (north)", "Thanh Bình")] + [(v, v) for v in self.added]

    def add_voice(self, name, path):
        self.added.append(name)

    def tone(self, text):
        speech = 0.2 * np.sin(np.arange(int(0.25 * self.sample_rate)) / 8).astype(np.float32)
        quiet = np.zeros(int(0.1 * self.sample_rate), dtype=np.float32)
        return np.concatenate([quiet, speech, quiet])

    def infer_batch(self, texts, voice, temperature):
        self.batches.append(len(texts))
        return [self.tone(t) for t in texts]

    def infer(self, text, voice, temperature):
        return self.tone(text)

    def save(self, audio, path):
        sf.write(str(path), audio, self.sample_rate, format="WAV")


def run_main(module, *argv):
    with patch.object(sys, "argv", ["tellio", *map(str, argv)]):
        module.main()


class Story(unittest.TestCase):
    """One two-chapter story, rendered once for every test in the class."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.patches = [patch.object(storage, "ROOT", cls.root), patch.object(voice, "VOICES", cls.root / "voices"),
                       patch.object(voice, "ROOT", cls.root), patch.object(voice, "load_tts", FakeTTS)]
        for p in cls.patches:
            p.start()
        cls.slug = "thu"
        folder = storage.story_dir(cls.slug)
        for n in (1, 2):
            (folder / "chapters" / f"{n:04d}").mkdir(parents=True)
            (folder / "chapters" / f"{n:04d}" / "raw.txt").write_text(RAW.format(n=n), encoding="utf-8")
        storage.save_json(folder / "book.json", {"title": "Thử Nghiệm", "chapters": [
            {"n": 1, "title": "Chương 1: Khởi đầu", "status": "fetched"},
            {"n": 2, "title": "Chương 2: Khởi đầu", "status": "fetched"}]})
        run_main(render, cls.slug, "--chapters", "1-2", "--voice", "Thanh Bình", "--video-only", "--keep-wav")

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def chapter(self, n):
        return storage.chapter_dir(self.slug, n)

    def test_every_step_ran(self):
        folder = self.chapter(1)
        for name in ("clean.txt", "script.json", "out/chuong-0001.wav", "out/chuong-0001.srt", "out/chuong-0001.mp4"):
            self.assertTrue((folder / name).is_file(), name)
        self.assertFalse((folder / "out/chuong-0001.mp3").exists())
        self.assertTrue((self.root / "stories/thu/cover.jpg").is_file())  # built from the title
        book = storage.load_json(storage.story_dir(self.slug) / "book.json")
        self.assertEqual([c["status"] for c in book["chapters"]], ["packaged", "packaged"])

    def test_join_timings_follow_the_trimmed_audio(self):
        script = storage.load_json(self.chapter(1) / "script.json")
        blocks = script["blocks"]
        self.assertEqual(blocks[0]["start"], 0.0)
        for b in blocks:
            self.assertAlmostEqual(b["end"] - b["start"], 0.25 + 2 * join.KEEP, delta=0.01)  # 0.1 s silence each side trimmed to 30 ms
        for a, b in zip(blocks, blocks[1:]):
            self.assertGreater(b["start"], a["end"])  # the pause between blocks
        audio, rate = sf.read(str(self.chapter(1) / "out/chuong-0001.wav"))
        self.assertAlmostEqual(len(audio) / rate, script["duration"], delta=0.05)
        # one picture a second: the mp4 ends on a whole second
        self.assertAlmostEqual(video.mp4_seconds(video.mp4_path(self.slug, 1)), script["duration"], delta=1.0)

    def copy(self, name):
        """A copy of chapter 1 as story <name>, for a test that changes files."""
        import shutil
        shutil.copytree(self.chapter(1), storage.chapter_dir(name, 1))
        storage.save_json(storage.story_dir(name) / "book.json", {"title": name, "chapters": [{"n": 1}]})
        shutil.copy(storage.story_dir(self.slug) / "cover.jpg", storage.story_dir(name) / "cover.jpg")
        return storage.chapter_dir(name, 1)

    def test_voice_reuses_existing_blocks(self):
        self.copy("reuse")
        tts = FakeTTS()
        voice.run("reuse", [1], "Thanh Bình", tts)
        self.assertEqual(tts.batches, [])  # every block's file exists already

    def test_changed_text_regenerates_only_that_block(self):
        folder = self.copy("changed")
        tts = FakeTTS()
        script = storage.load_json(folder / "script.json")
        script["blocks"][1]["text"] += " Thêm."
        storage.save_json(folder / "script.json", script)
        voice.run("changed", [1], "Thanh Bình", tts)
        self.assertEqual(tts.batches, [1])

    def test_package_mp3_and_video_then_deletes_wavs(self):
        folder = self.copy("pk")
        package.run("pk", [1], video=True)
        self.assertTrue((folder / "out/chuong-0001.mp3").stat().st_size > 0)
        self.assertTrue((folder / "out/chuong-0001.mp4").stat().st_size > 0)
        self.assertFalse((folder / "out/chuong-0001.wav").exists())
        self.assertFalse((folder / "segments").exists())

    def test_join_book(self):
        run_main(join_book, self.slug)
        out = storage.story_dir(self.slug)
        total = sum(video.mp4_seconds(video.mp4_path(self.slug, n)) for n in (1, 2))
        self.assertAlmostEqual(video.mp4_seconds(out / "thu.mp4"), total, delta=0.5)
        lines = (out / "thu-chapters.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "00:00 Chương 1: Khởi đầu")
        self.assertTrue(lines[1].startswith("00:0") and lines[1].endswith("Chương 2: Khởi đầu"))
        srt = (out / "thu.srt").read_text(encoding="utf-8")
        cues = sum(video.srt_path(self.slug, n).read_text(encoding="utf-8").count(" --> ") for n in (1, 2))
        self.assertEqual(srt.count(" --> "), cues)
        self.assertFalse((out / "groups").exists())

    def test_join_book_needs_every_mp4(self):
        with patch.object(join_book, "mp4_path", lambda slug, n: self.root / "none.mp4"), \
                self.assertRaises(SystemExit) as stop:
            run_main(join_book, self.slug)
        self.assertIn("no mp4", str(stop.exception))
        with self.assertRaises(SystemExit):
            run_main(join_book)

    def test_render_missing_skips_complete_chapters_and_restores_subtitles(self):
        calls = []
        srt = video.srt_path(self.slug, 2)
        saved = srt.read_text(encoding="utf-8")
        srt.unlink()
        with patch.object(process, "run_module", lambda module, args: calls.append(args)):
            run_main(render_missing, self.slug, "--chapters", "1-2")
        self.assertEqual(calls, [])
        self.assertEqual(srt.read_text(encoding="utf-8"), saved)

    def test_render_missing_renders_a_chapter_without_video(self):
        calls = []
        mp4 = video.mp4_path(self.slug, 1)
        mp4.rename(mp4.with_suffix(".bak"))
        try:
            with patch.object(process, "run_module", lambda module, args: calls.append((module, args))):
                render_missing.render(self.slug, [1])
        finally:
            mp4.with_suffix(".bak").rename(mp4)
        self.assertEqual(calls, [
            ("tellio.shared.render", [self.slug, "--chapters", 1, "--video-only", "--from", "clean", "--to", "voice"]),
            ("tellio.shared.render", [self.slug, "--chapters", 1, "--video-only", "--from", "join"])])

    def test_build_group_reuses_video_for_a_chapter_on_youtube(self):
        chs = [{"n": 1, "youtube_id": "abc"}, {"n": 2}]
        mp4, srt = video.build_group(self.slug, chs, [0.0, 10.0])
        self.assertFalse(mp4.exists())
        self.assertIn("00:00:10,", srt.read_text(encoding="utf-8"))
        self.assertEqual(video.clock(3725), "1:02:05")


class VoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for p in (patch.object(storage, "ROOT", self.root), patch.object(voice, "VOICES", self.root / "voices"),
                  patch.object(voice, "ROOT", self.root)):
            p.start()
            self.addCleanup(p.stop)
        folder = storage.chapter_dir("v", 1)
        folder.mkdir(parents=True)
        (folder / "clean.txt").write_text("Một câu.\n\n— Hai câu.\n", encoding="utf-8")
        storage.save_json(folder / "script.json", {"blocks": [{"id": 1, "text": "Một câu."}, {"id": 2, "text": "Hai câu."}]})

    def test_cloned_voice_is_added_once_and_its_clip_changes_the_hash(self):
        tts = FakeTTS()
        (self.root / "voices").mkdir()
        before = voice.block_hash("x", "ban", 0.7)
        (self.root / "voices/ban.wav").write_bytes(b"clip")
        voice.check_voice(tts, "ban")
        voice.check_voice(tts, "ban")
        self.assertEqual(tts.added, ["ban"])
        self.assertNotEqual(voice.block_hash("x", "ban", 0.7), before)
        self.assertNotEqual(voice.block_hash("x", "ban", 0.7, take=2), voice.block_hash("x", "ban", 0.7))

    def test_unknown_voice_stops(self):
        with self.assertRaises(SystemExit) as stop:
            voice.check_voice(FakeTTS(), "nobody")
        self.assertIn("Thanh Bình", str(stop.exception))

    def test_voices_test_and_whole(self):
        tts = FakeTTS()
        voice.voices_test(tts, "v", 1, ["Thanh Bình"], 2, {"temperature": 0.7})
        self.assertEqual((self.root / "voice_test/text.txt").read_text(encoding="utf-8"), "Một câu.\nHai câu.\n")
        self.assertTrue((self.root / "voice_test/Thanh Bình.wav").is_file())
        voice.whole(tts, "v", 1, "Thanh Bình", {"temperature": 0.7})
        self.assertTrue((storage.chapter_dir("v", 1) / "out/whole-Thanh Bình.wav").is_file())

    def test_batches_follow_batch_size(self):
        tts = FakeTTS()
        voice.voice_folder(tts, storage.chapter_dir("v", 1), "Thanh Bình", {"temperature": 0.7, "batch_size": 1})
        self.assertEqual(tts.batches, [1, 1])
        script = json.loads((storage.chapter_dir("v", 1) / "script.json").read_text(encoding="utf-8"))
        self.assertEqual([b["voice"] for b in script["blocks"]], ["Thanh Bình"] * 2)
        self.assertAlmostEqual(script["blocks"][0]["duration"], 0.45, places=2)

    def test_join_and_package_need_the_step_before(self):
        storage.save_json(self.root / "stories/v/book.json", {"title": "v", "chapters": [{"n": 1}]})
        with self.assertRaises(SystemExit) as stop:
            join.run("v", [1])
        self.assertIn("run tellio voice first", str(stop.exception))
        with self.assertRaises(SystemExit) as stop:
            package.run("v", [1])
        self.assertIn("run tellio join first", str(stop.exception))

    def test_trim_of_silence_is_empty(self):
        self.assertEqual(len(join.trim(np.zeros(100, dtype=np.float32), 24000)), 0)

    def test_chapter_arguments(self):
        args = arguments.chapter_parser("x").parse_args(["v", "--chapters", "1"])
        self.assertEqual((args.slug, storage.parse_chapters(args.chapters, args.slug)), ("v", [1]))
        with self.assertRaises(SystemExit):
            storage.parse_chapters("1-3", "v")
        with self.assertRaises(SystemExit):
            storage.parse_chapters("", "none")

    def test_cover_from_a_source_picture(self):
        from PIL import Image
        folder = storage.story_dir("v")
        storage.save_json(folder / "book.json", {"title": "Một Tên Sách Rất Dài Cho Bìa Thử", "chapters": []})
        Image.new("RGB", (300, 450), "#336699").save(folder / "cover-source.png")
        cover = package.find_cover("v")
        self.assertEqual((cover.name, Image.open(cover).size), ("cover.jpg", (1280, 720)))
        self.assertEqual(package.find_cover("v"), cover)
        self.assertIsNone(package.find_cover("none", build=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
