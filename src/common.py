"""Shared paths and small helpers for every Tellio module."""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
SCENE_MARK = "***"


def story_dir(slug):
    return ROOT / "stories" / slug


def chapter_dir(slug, n):
    return story_dir(slug) / "chapters" / f"{n:04d}"


def film_dir(name):
    """One folder per dubbed film: films/<name>/ (script.json, segments/, out/)."""
    return ROOT / "films" / name


def load_json(path, default=None):
    path = Path(path)
    if not path.exists():
        if default is not None:
            return default
        raise SystemExit(f"Missing file: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    """Write through a temp file, so a crash never leaves half a JSON file."""
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config(name):
    """Config files may hold "_comment" keys for people; code ignores them."""
    data = load_json(CONFIG / name)
    return {k: v for k, v in data.items() if not k.startswith("_")}


def parse_chapters(spec, slug):
    """'1-3,5' -> [1, 2, 3, 5]. Empty -> every fetched chapter."""
    folder = story_dir(slug) / "chapters"
    available = sorted(int(p.name) for p in folder.glob("[0-9][0-9][0-9][0-9]"))
    if not available:
        raise SystemExit(f"No chapters in {folder}. Run the fetcher first.")
    if not spec:
        return available
    wanted = set()
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            wanted.update(range(int(a), int(b) + 1))
        else:
            wanted.add(int(part))
    missing = sorted(wanted - set(available))
    if missing:
        raise SystemExit(f"Chapters not fetched yet: {missing}")
    return sorted(wanted)


def set_status(slug, n, status):
    path = story_dir(slug) / "book.json"
    book = load_json(path)
    for ch in book["chapters"]:
        if ch["n"] == n:
            ch["status"] = status
    save_json(path, book)


def chapter_parser(description):
    p = argparse.ArgumentParser(description=description)
    p.add_argument("slug", help="story folder name, e.g. quan-khi")
    p.add_argument("--chapters", default="", help="e.g. 1-3,5 (default: all fetched)")
    return p
