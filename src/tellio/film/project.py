"""Versioned film data, safe paths and immutable media manifests."""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import fcntl

from tellio.adapters.config import ROOT


DELIVERY = ("speech", "thought")   # a speaker's line is said aloud on camera, or heard as their inner voice


def is_narration(shot):
    return bool(shot.get("dialogue", "").strip()) and not shot.get("speaker")


def review_assets(plan):
    assets = list(plan["assets"])
    if any(is_narration(shot) for scene in plan["scenes"] for shot in scene["shots"]):
        assets.append({"id": "narrator", "name": "Narrator", "category": "narration",
                       "prompt": "Natural Vietnamese storytelling narration.",
                       "voice_sample": "Ba năm trôi qua, anh vẫn miệt mài với công việc. "
                                       "Dù phía trước còn nhiều thử thách, anh quyết tâm tìm ra sự thật."})
    return assets


def identifier(value, pattern=r"[a-z0-9][a-z0-9-]*"):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid film identifier: {value!r}")
    return value


def version(value, prefix="v"):
    return identifier(value, rf"{prefix}\d{{3}}")


def number(value):
    return identifier(value, r"\d{3}")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(value, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def digest(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def object_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def immutable(path, value):
    if path.exists():
        if read(path) != value:
            raise ValueError(f"Existing immutable data differs: {path.name}")
    else:
        save(path, value)


class Project:
    def __init__(self, story, episode, root=None):
        self.root = Path(root or ROOT / "ai-films").resolve()
        self.story = identifier(story)
        self.episode = identifier(episode, r"\d{4}")
        self.series = self.root / self.story
        self.folder = self.series / "episodes" / self.episode

    @classmethod
    def from_payload(cls, payload, root=None):
        return cls(payload["story"], payload["episode"], root)

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.series.resolve()):
            raise ValueError("Artifact is outside its series")
        return path

    def relative(self, path):
        return str(Path(path).resolve().relative_to(self.root))

    def plan_dir(self, rev="v001"):
        return self.folder / "plans" / version(rev)

    def shot_dir(self, scene, shot):
        return self.folder / "scenes" / number(scene) / "shots" / number(shot)

    def asset_dir(self, asset, rev):
        return self.series / "assets" / identifier(asset["category"]) / identifier(asset["id"]) / version(rev)

    @contextmanager
    def lock(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / "review.lock").open("a+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield

    @contextmanager
    def series_lock(self):
        self.series.mkdir(parents=True, exist_ok=True)
        with (self.series / "series.lock").open("a+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield

    def reserve_asset(self, asset):
        parent = self.asset_dir(asset, "v001").parent
        parent.mkdir(parents=True, exist_ok=True)
        versions = sorted(path.name for path in parent.glob("v[0-9][0-9][0-9]") if path.is_dir())
        revision = next_id(versions[-1]) if versions else "v001"
        (parent / revision).mkdir()
        return revision

    def state(self):
        return read(self.folder / "episode.json")

    def plan(self):
        return read(self.plan_dir(self.state()["version"]) / "episode.json")

    def current_plan(self, *, plan=None, selections=None):
        """The submitted plan with each shot's current screenplay revision and audio line."""
        if plan is None:
            plan = self.plan()
        for scene in plan["scenes"]:
            for index, shot in enumerate(scene["shots"]):
                sel = (self.selection(scene["id"], shot["id"]) if selections is None
                       else selections[f"{scene['id']}/{shot['id']}"])
                spec = with_audio_line(with_chinese(self.spec(scene["id"], shot["id"], sel["version"]), sel), sel)
                if sel.get("delivery"):
                    spec["delivery"] = sel["delivery"]
                if "continues_from" in sel:   # linked on a still change; "" = a new moment
                    spec["continues_from"] = sel["continues_from"] or None
                scene["shots"][index] = spec
        return plan

    def shots(self):
        for scene in self.plan()["scenes"]:
            for shot in scene["shots"]:
                yield scene["id"], shot

    def spec(self, scene, shot, rev):
        return read(self.shot_dir(scene, shot) / "specs" / f"{version(rev)}.json")

    def selection(self, scene, shot):
        return read(self.shot_dir(scene, shot) / "selection.json")

    def selection_path(self, scene, shot):
        return self.shot_dir(scene, shot) / "selection.json"

    def keyframe(self, p):
        return self.shot_dir(p["scene"], p["shot"]) / "keyframes" / version(p["version"]) / f"{version(p['keyframe'], 'k')}.png"

    def take_dir(self, p):
        return self.shot_dir(p["scene"], p["shot"]) / "takes" / version(p["version"]) / version(p["take"], "t")

    def audio(self, p):
        directory = self.folder / "scenes" / number(p["scene"]) / "audio" / number(p["shot"]) / version(p["version"])
        if p.get("audio_revision"):
            directory /= "audio-" + version(p["audio_revision"])
        return directory / "voice.wav"

    def check_dir(self, p):
        directory = self.take_dir(p)
        return directory / ("audio-" + version(p["audio_revision"])) if p.get("audio_revision") else directory

    def export_dir(self, rev):
        return self.folder / "out" / version(rev)

    def manifest(self, path, **metadata):
        return {"path": self.relative(path), "sha256": digest(path), "bytes": path.stat().st_size, **metadata}

    def verify(self, item):
        path = self.path(item["path"])
        if not path.is_file() or path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]:
            raise ValueError(f"Missing or changed artifact: {path.name}")
        return path


def next_id(value):
    n = int(value[1:]) + 1
    if n > 999:
        raise ValueError("Candidate limit reached")
    return f"{value[0]}{n:03d}"


def with_chinese(spec, selection):
    """A shot's Mandarin line: the spec's, or one added on review to a shot planned without it."""
    return {**spec, "dialogue_zh": selection["dialogue_zh"]} if selection.get("dialogue_zh") else spec


def with_audio_line(spec, selection):
    if selection.get("thought"):
        return {**spec, "dialogue": selection["thought"], "dialogue_zh": selection["thought_zh"], "delivery": "thought"}
    if not selection.get("narration"):
        return spec
    return {**spec, "dialogue": selection["narration"], "speaker": "", "dialogue_zh": ""}
