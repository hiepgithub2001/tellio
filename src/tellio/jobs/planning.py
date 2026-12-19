"""Turn existing stories and video IDs into queue tasks without re-uploading them."""

from collections import defaultdict

from tellio.core.config import load_config
from tellio.core.storage import load_json, story_dir
from tellio.jobs.models import PlannedTask, Status
from tellio.media.video import mp4_path, srt_path
from tellio.publishing.metadata import has_books_and_dedicated_target, pending_playlists


def youtube_config(story):
    cfg = load_config("youtube.json")
    cfg.update(cfg.get("stories", {}).get(story, {}))
    return cfg


def ready(story, numbers):
    return all(path.is_file() and path.stat().st_size > 0
               for n in numbers for path in (mp4_path(story, n), srt_path(story, n)))


def metadata_complete(chapters, cfg):
    return (all(c.get("youtube_id") and c.get("youtube_captions") and c.get("youtube_thumbnail")
                for c in chapters)
            and not pending_playlists(chapters, cfg)
            and not has_books_and_dedicated_target(chapters, cfg))


def plan_story(story, group_size, numbers=None, priority=0, queued=()):
    if group_size < 1:
        raise ValueError("Group size must be positive.")
    book = load_json(story_dir(story) / "book.json")
    chapters = sorted(book["chapters"], key=lambda c: c["n"])
    selected = set(numbers) if numbers is not None else {c["n"] for c in chapters}
    if selected - {c["n"] for c in chapters}:
        raise ValueError("Some selected chapters are missing.")
    already_queued = {n for task in queued for n in task.chapters}
    selected -= already_queued
    cfg = youtube_config(story)
    existing = defaultdict(list)
    for chapter in chapters:
        if chapter.get("youtube_id"):
            existing[chapter["youtube_id"]].append(chapter)
    groups = []
    pending = []
    for chapter in chapters:
        n = chapter["n"]
        if n not in selected or chapter.get("youtube_id"):
            if pending:
                groups.append((pending, None))
                pending = []
            if n in selected and chapter.get("youtube_id"):
                video_id = chapter["youtube_id"]
                members = existing[video_id]
                if members[0]["n"] == n:
                    if not all(c["n"] in selected for c in members):
                        raise ValueError(f"Selection includes only part of existing video {video_id}.")
                    groups.append((members, video_id))
            elif n not in selected and chapter.get("youtube_id"):
                members = existing[chapter["youtube_id"]]
                if any(c["n"] in selected for c in members):
                    raise ValueError("Selection includes only part of an existing video.")
            continue
        pending.append(chapter)
        if len(pending) == group_size:
            groups.append((pending, None))
            pending = []
    if pending:
        groups.append((pending, None))
    result = []
    for members, video_id in groups:
        chapter_numbers = tuple(c["n"] for c in members)
        if video_id:
            status = Status.UPLOADED if metadata_complete(members, cfg) else Status.VIDEO_UPLOADED
        else:
            status = Status.RENDERED if ready(story, chapter_numbers) else Status.PENDING
        result.append(PlannedTask(story, chapter_numbers, status, priority, video_id))
    return result
