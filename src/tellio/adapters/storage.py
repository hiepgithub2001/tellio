"""File-based story and film storage shared by the processing pipeline."""

import json
from contextlib import contextmanager
from pathlib import Path

from tellio.adapters.config import ROOT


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
    with edit_book(slug) as book:
        for ch in book["chapters"]:
            if ch["n"] == n:
                ch["status"] = status


@contextmanager
def edit_book(slug):
    """Serialize chapter updates from the NAS and GPU PC on the shared filesystem."""
    path = story_dir(slug) / "book.json"
    with path.with_suffix(".lock").open("a+b") as lock:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        book = load_json(path)
        yield book
        save_json(path, book)


def save_chapters(slug, chapters):
    """Persist a video's chapters without replacing another worker's chapter updates."""
    updates = {chapter["n"]: chapter for chapter in chapters}
    with edit_book(slug) as book:
        for index, chapter in enumerate(book["chapters"]):
            if chapter["n"] in updates:
                book["chapters"][index] = dict(updates[chapter["n"]])
