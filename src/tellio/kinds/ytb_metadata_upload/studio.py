"""The thumbnail, playlist and Vietnamese subtitles of a video already on YouTube, set in YouTube Studio's
Chrome (adapters/studio_browser.py): no API quota. Studio replaces a thumbnail, ticks a playlist only once
and replaces a subtitle draft, so a retry never makes duplicates."""

from tellio.adapters import studio_browser
from tellio.adapters.config import load_config
from tellio.adapters.storage import save_chapters
from tellio.film.project import Project
from tellio.kernel.job import Done
from tellio.shared.package import find_cover
from tellio.shared.upload import has_books_and_dedicated_target, pending_playlists
from tellio.shared.video import build_group, srt_path


def thumbnail(project, target):
    """The first shot's approved still as a 1280×720 JPEG under YouTube's 2 MB limit."""
    from PIL import Image
    scene = project.plan()["scenes"][0]
    still = project.selection(scene["id"], scene["shots"][0]["id"])["still_approved"]
    if not still:
        return None
    with Image.open(project.verify(still["artifact"])) as image:
        image.convert("RGB").resize((1280, 720)).save(target, "JPEG", quality=88)
    return target


def film(job, ctx, clip):
    """ytb_metadata_upload: thumbnail, playlist and Vietnamese subtitles through YouTube Studio's Chrome, after
    the clip job (`clip`) put the video up: no API quota. Studio replaces a thumbnail, ticks a playlist only
    once and replaces a subtitle draft, so a retry never makes duplicates."""
    p, cp = job.payload, job.checkpoint
    video_id, name = clip.checkpoint.get("youtube_id"), clip.checkpoint.get("playlist_name")
    if not video_id or not name:
        raise RuntimeError(f"Upload job {clip.id} has no video or playlist yet")
    project = Project.from_payload(p)
    directory = project.export_dir(p["version"])
    srt = directory / "episode.srt"
    url = load_config("youtube.json").get("studio_cdp_url", studio_browser.URL)
    if not cp.get("youtube_thumbnail") or not cp.get("youtube_playlist"):
        image = None if cp.get("youtube_thumbnail") else thumbnail(project, directory / "thumbnail.jpg")
        with studio_browser.connection(url) as studio:
            studio.details(video_id, thumbnail=image, playlist=None if cp.get("youtube_playlist") else name)
        ctx.save(youtube_thumbnail=True, youtube_playlist=True)
    if not cp.get("youtube_captions"):
        if not srt.is_file():
            raise FileNotFoundError("The episode subtitles are missing: rebuild the export")
        with studio_browser.connection(url) as studio:
            studio.subtitles(video_id, srt)
        ctx.save(youtube_captions=True)
    return Done()


def audiobook(slug, chs, starts, cfg):
    """A ytb_metadata_upload job: the playlist, thumbnail and Vietnamese subtitles of chs' video, already on
    YouTube, through YouTube Studio's Chrome (no API quota). The playlist is the story's own (playlist_id) or
    the shared books playlist; a video moving to its story's own leaves the books one. A group's subtitles
    are joined again from its chapters."""
    vid = chs[0]["youtube_id"]
    label = f"{chs[0]['n']:04d}" + (f"-{chs[-1]['n']:04d}" if len(chs) > 1 else "")

    def mark(key):
        for c in chs:
            c[key] = True
        save_chapters(slug, chs)

    srt = srt_path(slug, chs[0]["n"]) if len(chs) == 1 else build_group(slug, chs, starts, reuse_video=True)[1]
    url = cfg.get("studio_cdp_url", studio_browser.URL)
    try:
        thumbnail_due = not all(c.get("youtube_thumbnail") for c in chs)
        books_id = cfg.get("books_playlist_id")
        moving = has_books_and_dedicated_target(chs, cfg)
        target = cfg["playlist_id"] if moving else next(iter(pending_playlists(chs, cfg)), None)
        if thumbnail_due or target:
            with studio_browser.connection(url) as browser:
                name = browser.playlist_title(target) if target else None
                leave = browser.playlist_title(books_id) if moving else None
                browser.details(vid, thumbnail=find_cover(slug) if thumbnail_due else None,
                                playlist=name, remove_playlist=leave)
            if thumbnail_due:
                mark("youtube_thumbnail")
                print(f"  [{label}] thumbnail set in Studio")
            if target:
                for c in chs:
                    ids = c.setdefault("youtube_playlist_ids", [])
                    if moving and books_id in ids:
                        ids.remove(books_id)
                    if target not in ids:
                        ids.append(target)
                mark("youtube_playlist")
                print(f"  [{label}] added to playlist {name!r} in Studio")
        if not all(c.get("youtube_captions") for c in chs):
            if not srt.is_file() or not srt.stat().st_size:
                raise RuntimeError("Vietnamese subtitle file is missing.")
            with studio_browser.connection(url) as browser:
                browser.subtitles(vid, srt)
            mark("youtube_captions")
            print(f"  [{label}] subtitles added in Studio")
    finally:
        if len(chs) > 1:
            srt.unlink(missing_ok=True)
    for c in chs:
        c["status"] = "uploaded"
    save_chapters(slug, chs)
