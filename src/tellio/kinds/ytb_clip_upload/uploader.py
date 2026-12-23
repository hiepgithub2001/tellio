#!/usr/bin/env python3
"""Upload: out/chuong-NNNN.mp4 (+ .srt, cover) -> a YouTube video

Uses the YouTube Data API. One-time setup (see README, "Upload to YouTube"):
  Google Cloud project -> enable "YouTube Data API v3" -> OAuth client of type
  "Desktop app" -> download its JSON to secrets/youtube_client.json.
  The first run prints a sign-in link; the token is then kept in
  secrets/youtube_token.json. secrets/ is gitignored.

Each upload is saved in book.json (youtube_id), so a rerun skips chapters
already on YouTube and resumes after a crash or a full daily quota.
Videos are marked as AI-made (YouTube's synthetic-media label), as the voice is.

The chapters given become ONE video: their mp4s are joined (merged subtitles,
chapter markers in the description). The quota counts uploads, not minutes, so
--chapters 21-40 costs the same as one chapter. Over 15 min needs a phone-verified
channel. tellio publish runs the whole pipeline and then this.

Usage:
  tellio upload <slug> --chapters 21-40 --dry-run    # show what would go up
  tellio upload <slug> --chapters 21-40 [--privacy unlisted]
  tellio upload <slug> --chapters 4                   # one chapter, one video
  tellio upload <slug> --chapters 21-100 --group 20   # 4 videos of 20 chapters
  tellio upload <slug> --login                        # only sign in
  tellio upload <slug> --create-playlist "Quan Khí"     # make it (or find it), save its id for this story
"""

from tellio.shared.arguments import chapter_parser
from tellio.adapters.config import load_config
from tellio.adapters.storage import chapter_dir, load_json, parse_chapters, save_chapters, story_dir
from tellio.shared.video import build_group, clock, mp4_path, mp4_seconds
from tellio.kinds.ytb_clip_upload.metadata import group_metadata, has_books_and_dedicated_target, metadata, pending_playlists
from tellio.adapters.youtube import (upload_lock, TOKEN, QuotaExceeded, call, create_playlist, daily_limit,
                                     login, long_uploads_allowed, other_channel_playlist,
                                     prepare_resumable, remove_from_playlist, add_subtitles, UploadUncertain)
from tellio.shared.package import find_cover
from tellio.adapters import studio_browser

SHORT_LIMIT = 15 * 60


def upload_video(yt, slug, book, chs, starts, cfg, privacy, session=None, strict_metadata=False, with_metadata=True):
    """One YouTube video for chs: a single chapter, or a group joined into one file, and its playlists. With
    cfg metadata_via "studio", the thumbnail and subtitles go through YouTube Studio's Chrome (no API quota).
    with_metadata=False (a ytb_clip_upload job) uploads only the video: the playlists, thumbnail and subtitles
    are its follow-up ytb_metadata_upload job's."""
    studio = cfg.get("metadata_via") == "studio"
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    ch, label = chs[0], label_of(chs)
    if len(chs) == 1:
        out = chapter_dir(slug, ch["n"]) / "out"
        mp4, srt = out / f"chuong-{ch['n']:04d}.mp4", out / f"chuong-{ch['n']:04d}.srt"
        meta = metadata(book, ch, cfg, privacy)
    else:
        mp4, srt = build_group(slug, chs, starts, reuse_video=bool(session and session.uri))
        meta = group_metadata(book, chs, starts, cfg, privacy)

    def mark(key, value):  # every chapter of the video carries the video's state
        for c in chs:
            c[key] = value

    existing_video = bool(ch.get("youtube_id"))
    if strict_metadata and not srt.is_file() and not all(c.get("youtube_captions") for c in chs):
        raise RuntimeError("Vietnamese subtitle file is missing.")
    if not existing_video:
        if session and session.uri and not mp4.is_file():
            raise UploadUncertain("The merged video for a resumable upload is missing.")
        media = MediaFileUpload(str(mp4), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = yt.videos().insert(part="snippet,status", body=meta, media_body=media)
        try:
            response = prepare_resumable(request, mp4, session) if session else None
            while response is None:
                progress, response = request.next_chunk()
                if progress:
                    print(f"\r  [{label}] uploading {progress.progress() * 100:3.0f}%", end="", flush=True)
        except HttpError as e:
            if daily_limit(e):
                raise QuotaExceeded from e
            raise
        mark("youtube_id", response["id"])
        if session:
            session.completed(response["id"])
        if len(chs) > 1:
            for c, t in zip(chs, starts):
                c["youtube_start"] = round(t, 1)
        save_chapters(slug, chs)
        print(f"\r  [{label}] uploaded: https://youtu.be/{ch['youtube_id']}")
    vid = ch["youtube_id"]

    if strict_metadata and len(chs) > 1:
        # Once the video ID is durable, the original chapter files are enough for metadata retries.
        mp4.unlink(missing_ok=True)

    cover = find_cover(slug)
    thumbnail_due = with_metadata and not all(c.get("youtube_thumbnail") for c in chs)
    if thumbnail_due and studio:
        with studio_browser.connection(cfg.get("studio_cdp_url", studio_browser.URL)) as browser:
            browser.details(vid, thumbnail=cover)
        mark("youtube_thumbnail", True)
        save_chapters(slug, chs)
    elif thumbnail_due:
        try:
            media = MediaFileUpload(str(cover), mimetype="image/jpeg" if cover.suffix == ".jpg" else "image/png")
            call(yt.thumbnails().set(videoId=vid, media_body=media))
            mark("youtube_thumbnail", True)
            save_chapters(slug, chs)
        except HttpError as e:  # custom thumbnails need a phone-verified channel
            if strict_metadata:
                raise
            print(f"  [{label}] thumbnail skipped ({e.resp.status}): verify the channel at youtube.com/verify")

    books_id = cfg.get("books_playlist_id")
    moving_from_books = has_books_and_dedicated_target(chs, cfg)
    targets = [] if not with_metadata else [cfg["playlist_id"]] if moving_from_books else pending_playlists(chs, cfg)
    for playlist_id in targets:
        other_id = None
        if existing_video and playlist_id == books_id and not cfg.get("playlist_id"):
            other_id = other_channel_playlist(yt, vid, books_id)
        if other_id:
            playlist_id = other_id
        else:
            # Check YouTube before retrying, including uploads with older metadata.
            items = call(yt.playlistItems().list(part="id", playlistId=playlist_id, videoId=vid, maxResults=1))
            if not items["items"]:
                call(yt.playlistItems().insert(part="snippet", body={"snippet": {
                    "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": vid}}}))
                print(f"  [{label}] added to playlist {playlist_id}")
        if moving_from_books or other_id:
            remove_from_playlist(yt, books_id, vid)
        for c in chs:
            memberships = c.setdefault("youtube_playlist_ids", [])
            if (moving_from_books or other_id) and books_id in memberships:
                memberships.remove(books_id)
            if playlist_id not in memberships:
                memberships.append(playlist_id)
        mark("youtube_playlist", True)
        save_chapters(slug, chs)

    # Subtitles last: the dearest call (400 units), so a spent quota leaves only them for tomorrow.
    captions_due = with_metadata and srt.exists() and not all(c.get("youtube_captions") for c in chs)
    if captions_due and studio:
        with studio_browser.connection(cfg.get("studio_cdp_url", studio_browser.URL)) as browser:
            browser.subtitles(vid, srt)
        mark("youtube_captions", True)
        save_chapters(slug, chs)
        print(f"  [{label}] subtitles added in Studio")
    elif captions_due:
        def remember(sent):
            for c in chs:
                if sent:
                    c["youtube_captions_sent"] = True
                else:
                    c.pop("youtube_captions_sent", None)
            save_chapters(slug, chs)
        add_subtitles(yt, vid, srt, any(c.get("youtube_captions_sent") for c in chs), remember)
        mark("youtube_captions", True)
        for c in chs:
            c.pop("youtube_captions_sent", None)
        save_chapters(slug, chs)
        print(f"  [{label}] subtitles added")

    if with_metadata:
        mark("status", "uploaded")
        save_chapters(slug, chs)
    if len(chs) > 1:  # the joined files were only for the upload; the chapter mp4s stay
        mp4.unlink(missing_ok=True)
        srt.unlink(missing_ok=True)


def label_of(chs):
    return f"{chs[0]['n']:04d}" if len(chs) == 1 else f"{chs[0]['n']:04d}-{chs[-1]['n']:04d}"


def run(slug, chapters, privacy=None, dry_run=False, group=None):
    """Upload the chapters as one video, or as videos of `group` chapters each."""
    if dry_run:
        return _run(slug, chapters, privacy, dry_run, group)
    with upload_lock() as locked:
        if not locked:
            raise SystemExit("Another upload is running. Try again after it finishes.")
        return _run(slug, chapters, privacy, dry_run, group)


def _run(slug, chapters, privacy, dry_run, group):
    cfg = load_config("youtube.json")
    cfg.update(cfg.get("stories", {}).get(slug, {}))  # this story's own settings win
    privacy = privacy or cfg["privacy"]
    book = load_json(story_dir(slug) / "book.json")
    by_n = {ch["n"]: ch for ch in book["chapters"]}

    group = group or len(chapters)
    todo = []  # (chapters, start time of each in the video)
    for i in range(0, len(chapters), group):
        chs = [by_n[n] for n in chapters[i:i + group]]
        label, ids = label_of(chs), {c.get("youtube_id") for c in chs}
        missing = [c["n"] for c in chs if not mp4_path(slug, c["n"]).exists()]
        if len(ids) > 1:
            print(f"  [{label}] some of these chapters are already in another video: "
                  f"a video never mixes uploaded and new chapters: choose --chapters after the last uploaded one")
        elif (all(c.get("status") == "uploaded" and c.get("youtube_thumbnail")
                  and c.get("youtube_captions") for c in chs)
              and not pending_playlists(chs, cfg) and not has_books_and_dedicated_target(chs, cfg)):
            print(f"  [{label}] already on YouTube: https://youtu.be/{chs[0]['youtube_id']}")
        elif missing and not chs[0].get("youtube_id"):
            print(f"  [{label}] no mp4 for chapter(s) {missing[:5]}: run tellio publish, "
                  f"or  tellio render {slug} --chapters {chapters[0]}-{chapters[-1]} --video-only  first")
        else:
            starts, t = [], 0.0
            for c in chs:  # mp4 durations, so markers and subtitles line up with the joined video
                starts.append(t)
                t += mp4_seconds(mp4_path(slug, c["n"])) if not missing else 0
            todo.append((chs, starts, t))

    if dry_run:
        for chs, starts, total in todo:
            meta = metadata(book, chs[0], cfg, privacy) if len(chs) == 1 else \
                group_metadata(book, chs, starts, cfg, privacy)
            note = "  needs a phone-verified channel (over 15 min)" if total > SHORT_LIMIT else ""
            print(f"\n  [{label_of(chs)}] {meta['snippet']['title']}  ({privacy}, {clock(total)}){note}")
            print("  " + meta["snippet"]["description"].replace("\n", "\n  "))
        print(f"\n{len(todo)} video(s), {sum(len(c) for c, _, _ in todo)} chapter(s) would be uploaded, "
              f"about {len(todo) * 2050} of the 10,000 daily API units. Nothing was sent.")
        return
    if not todo:
        return

    yt = login()
    if any(total > SHORT_LIMIT and not chs[0].get("youtube_id") for chs, _, total in todo) \
            and not long_uploads_allowed(yt):
        raise SystemExit("These videos are over 15 min, which YouTube allows only on a phone-verified "
                         "channel: verify it at youtube.com/verify, or upload fewer chapters.")
    for i, (chs, starts, _) in enumerate(todo):
        try:
            upload_video(yt, slug, book, chs, starts, cfg, privacy)
        except QuotaExceeded as q:
            which = ("the API quota (resets at midnight Pacific time)" if b"quotaExceeded" in q.__cause__.content
                     else "the channel's upload cap (frees up 24 h after each upload)")
            raise SystemExit(f"YouTube's daily limit reached after {i} video(s): {which}. "
                             "Rerun the same command later: it picks up where it stopped.")


if __name__ == "__main__":
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--privacy", choices=["private", "unlisted", "public"], help="default: config/youtube.json")
    p.add_argument("--dry-run", action="store_true", help="show titles and descriptions, send nothing")
    p.add_argument("--group", type=int, metavar="N", help="N chapters per video (default: the whole range is one video)")
    p.add_argument("--login", action="store_true", help="only sign in and save the token")
    p.add_argument("--create-playlist", metavar="NAME", help="find or create a playlist, save its id")
    args = p.parse_args()
    if args.create_playlist:
        create_playlist(args.create_playlist, args.privacy or load_config("youtube.json")["privacy"], args.slug)
    elif args.login:
        login()
        print(f"Signed in. Token saved to {TOKEN}")
    else:
        run(args.slug, parse_chapters(args.chapters, args.slug), args.privacy, args.dry_run, args.group)
