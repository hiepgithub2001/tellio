"""Shared by the ytb_clip_upload and ytb_metadata_upload jobs: a story's YouTube settings, which video a
chapter group belongs to, which playlist it still needs, and where each chapter starts in it."""

from tellio.adapters.config import load_config
from tellio.adapters.storage import load_json, story_dir
from tellio.adapters.youtube import UploadUncertain
from tellio.shared.video import mp4_path, mp4_seconds


def youtube_config(story):
    """config/youtube.json with this story's own settings on top."""
    cfg = load_config("youtube.json")
    cfg.update(cfg.get("stories", {}).get(story, {}))
    return cfg


def pending_playlists(chs, cfg):
    """The playlist a group's video still needs: the story's own, else the shared books one."""
    dedicated_id = cfg.get("playlist_id")
    books_id = cfg.get("books_playlist_id")
    if not dedicated_id and any(
        any(playlist_id != books_id for playlist_id in ch.get("youtube_playlist_ids", []))
        for ch in chs
    ):
        return []
    target = dedicated_id or books_id
    return [target] if target and any(target not in ch.get("youtube_playlist_ids", []) for ch in chs) else []


def has_books_and_dedicated_target(chs, cfg):
    books_id = cfg.get("books_playlist_id")
    dedicated_id = cfg.get("playlist_id")
    return bool(books_id and dedicated_id and books_id != dedicated_id and any(
        books_id in ch.get("youtube_playlist_ids", []) for ch in chs
    ))


def load_video(story, numbers, saved_id):
    """book.json, this group's chapters, and the video they already belong to, if any."""
    book = load_json(story_dir(story) / "book.json")
    by_number = {chapter["n"]: chapter for chapter in book["chapters"]}
    missing = [n for n in numbers if n not in by_number]
    if missing:
        raise UploadUncertain(f"Chapters {missing} are not in book.json.")
    chapters = [by_number[n] for n in numbers]
    ids = {c["youtube_id"] for c in chapters if c.get("youtube_id")}
    if saved_id:
        ids.add(saved_id)
    if len(ids) > 1:
        raise UploadUncertain("The group's chapters already belong to different videos.")
    video_id = next(iter(ids), None)
    if video_id:
        if not saved_id and any(not c.get("youtube_id") for c in chapters):
            raise UploadUncertain("Only some chapters in this group have an existing video ID.")
        outside = [c["n"] for c in book["chapters"] if c.get("youtube_id") == video_id and c["n"] not in numbers]
        if outside:
            raise UploadUncertain("The existing video includes chapters outside this group.")
    return book, chapters, video_id


def starts_of(story, numbers, chapters, existing_video, saved_duration):
    """Where each chapter starts in the group video, and the video's length."""
    if existing_video and all("youtube_start" in c for c in chapters):
        return [c["youtube_start"] for c in chapters], saved_duration
    starts, total = [], 0.0
    for n in numbers:
        starts.append(total)
        video = mp4_path(story, n)
        if video.is_file():
            total += mp4_seconds(video)
        elif len(chapters) > 1:
            raise RuntimeError(f"Chapter {n} needs its video or saved subtitle offset.")
    return starts, total
