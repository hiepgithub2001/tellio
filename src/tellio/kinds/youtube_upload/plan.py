"""`tellio jobs plan`: split a story into video groups, and add the jobs a person asks for.
Each group gets a youtube_upload job; a group whose files are not rendered also gets an
audiobook_render job first. Each upload waits for the story's previous upload."""

from collections import defaultdict
from dataclasses import dataclass

from tellio.adapters.storage import load_json, story_dir
from tellio.shared.video import ready
from tellio.kinds.youtube_upload.metadata import metadata_complete, youtube_config


@dataclass(frozen=True)
class Group:
    story: str
    chapters: tuple[int, ...]
    state: str                 # uploaded | video (exists, metadata missing) | rendered | render
    youtube_id: str | None = None


def key(kind, story, chapters):
    return f"{kind}:{story}:{chapters[0]}-{chapters[-1]}"


def plan_story(story, group_size, numbers=None, taken=()):
    """Groups of up to group_size new chapters; chapters already on one video stay together.
    `taken`: chapter numbers already in a job, left out."""
    if group_size < 1:
        raise ValueError("Group size must be positive.")
    book = load_json(story_dir(story) / "book.json")
    chapters = sorted(book["chapters"], key=lambda c: c["n"])
    selected = set(numbers) if numbers is not None else {c["n"] for c in chapters}
    if selected - {c["n"] for c in chapters}:
        raise ValueError("Some selected chapters are missing.")
    selected -= set(taken)
    cfg = youtube_config(story)
    existing = defaultdict(list)
    for chapter in chapters:
        if chapter.get("youtube_id"):
            existing[chapter["youtube_id"]].append(chapter)
    groups, pending = [], []
    for chapter in chapters:
        n = chapter["n"]
        if n not in selected or chapter.get("youtube_id"):
            if pending:
                groups.append((pending, None))
                pending = []
            if chapter.get("youtube_id"):
                members = existing[chapter["youtube_id"]]
                inside = [c["n"] in selected for c in members]
                if any(inside) and not all(inside):
                    raise ValueError(f"Selection includes only part of existing video {chapter['youtube_id']}.")
                if n in selected and members[0]["n"] == n:
                    groups.append((members, chapter["youtube_id"]))
            continue
        pending.append(chapter)
        if len(pending) == group_size:
            groups.append((pending, None))
            pending = []
    if pending:
        groups.append((pending, None))
    result = []
    for members, video_id in groups:
        numbers_ = tuple(c["n"] for c in members)
        if video_id:
            state = "uploaded" if metadata_complete(members, cfg) else "video"
        else:
            state = "rendered" if ready(story, numbers_) else "render"
        result.append(Group(story, numbers_, state, video_id))
    return result


def previous_upload(store, story, first):
    """The story's upload job just before chapter `first`, to wait for."""
    best = None
    for job in store.all().values():
        p = job.payload
        if job.kind == "youtube_upload" and p.get("story") == story and p["chapters"][-1] < first:
            if best is None or p["chapters"][-1] > best.payload["chapters"][-1]:
                best = job
    return best


def taken_chapters(store, story):
    return {n for job in store.all().values() if job.kind == "youtube_upload"
            and job.payload.get("story") == story for n in job.payload["chapters"]}


def add_groups(store, groups, priority=0):
    """Add the jobs for planned groups in chapter order; returns the ids added."""
    added = []
    for g in sorted(groups, key=lambda g: g.chapters[0]):
        payload = {"story": g.story, "chapters": list(g.chapters)}
        before = previous_upload(store, g.story, g.chapters[0])
        depends = [before.id] if before else []
        if g.state == "uploaded":
            job_id, new = store.add("youtube_upload", payload, priority=priority, key=key("youtube_upload", g.story, g.chapters),
                                    status="done", checkpoint={"youtube_id": g.youtube_id})
            added += [job_id] if new else []
            continue
        if g.state == "render":
            render_id, new = store.add("audiobook_render", payload, priority=priority,
                                       key=key("audiobook_render", g.story, g.chapters))
            added += [render_id] if new else []
            depends.append(render_id)
        checkpoint = {"youtube_id": g.youtube_id} if g.youtube_id else None
        job_id, new = store.add("youtube_upload", payload, priority=priority, depends_on=depends,
                                key=key("youtube_upload", g.story, g.chapters), checkpoint=checkpoint)
        added += [job_id] if new else []
    return added
