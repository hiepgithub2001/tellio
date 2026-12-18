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
channel. txt_to_youtube.py runs the whole pipeline and then this.

Usage:
  python src/upload.py <slug> --chapters 21-40 --dry-run    # show what would go up
  python src/upload.py <slug> --chapters 21-40 [--privacy unlisted]
  python src/upload.py <slug> --chapters 4                   # one chapter, one video
  python src/upload.py <slug> --chapters 21-100 --group 20   # 4 videos of 20 chapters
  python src/upload.py <slug> --login                        # only sign in
  python src/upload.py <slug> --create-playlist "Quan Khí"     # make it (or find it), save its id for this story
"""

import os
import re
import subprocess

from common import CONFIG, ROOT, chapter_dir, chapter_parser, load_config, load_json, parse_chapters, save_json, story_dir
from package import FFMPEG, ffmpeg, find_cover, stamp

SECRETS = ROOT / "secrets"
CLIENT = SECRETS / "youtube_client.json"
TOKEN = SECRETS / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.force-ssl"]  # force-ssl: captions, playlists
REDIRECT = "http://localhost:8765/"
SHORT_LIMIT = 15 * 60  # longer videos need a phone-verified channel
MIN_CHAPTER_SECONDS = 10


class QuotaExceeded(Exception):
    pass


def daily_limit(e):
    """The API's daily quota (403 quotaExceeded) or YouTube's own cap on videos a channel
    may upload per day (400 uploadLimitExceeded): both mean "try again tomorrow"."""
    return b"quotaExceeded" in e.content or b"uploadLimitExceeded" in e.content


def login():
    """A signed-in YouTube client. Works on a machine without a browser:
    open the link anywhere, then paste back the address the browser ends on."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES) if TOKEN.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        if not CLIENT.exists():
            raise SystemExit(f"Missing {CLIENT}: download the OAuth client JSON (Desktop app) there. See README.")
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES, redirect_uri=REDIRECT)
        url, _ = flow.authorization_url(access_type="offline", prompt="consent")
        print(f"\n1. Open this link and allow access:\n\n{url}\n")
        print("2. The browser then fails to load a localhost page. That is expected:")
        answer = input("   copy the full address from the address bar and paste it here: ").strip()
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # the redirect is http://localhost, never sent anywhere
        flow.fetch_token(authorization_response=answer)
        creds = flow.credentials
    SECRETS.mkdir(exist_ok=True)
    TOKEN.write_text(creds.to_json(), encoding="utf-8")
    TOKEN.chmod(0o600)
    return build("youtube", "v3", credentials=creds)


def metadata(book, ch, cfg, privacy):
    fields = {"book": book["title"], "chapter_title": ch.get("title") or f"Chương {ch['n']}",
              "n": ch["n"], "book_tag": book["title"].replace(" ", "")}
    title = cfg["title"].format(**fields).replace("<", "").replace(">", "")  # YouTube refuses < >
    return {
        "snippet": {"title": title[:100], "description": cfg["description"].format(**fields)[:5000],
                    "tags": cfg["tags"], "categoryId": cfg["category"],
                    "defaultLanguage": "vi", "defaultAudioLanguage": "vi"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": True},
    }


def group_metadata(book, chs, starts, cfg, privacy):
    """One video for several chapters: 'time title' lines become YouTube chapter markers."""
    markers = []
    for ch, start in zip(chs, starts):
        title = ch.get("title") or f"Chương {ch['n']}"
        if markers and int(start) - int(markers[-1][0]) < MIN_CHAPTER_SECONDS:
            # Keep short part dividers in the video and label the following chapter with them.
            previous_start, previous_title = markers[-1]
            markers[-1] = (previous_start, f"{previous_title} – {title}")
        else:
            markers.append((start, title))
    lines = "\n".join(f"{clock(start)} {title}" for start, title in markers)
    fields = {"book": book["title"], "first": chs[0]["n"], "last": chs[-1]["n"],
              "book_tag": book["title"].replace(" ", ""), "chapters": lines}
    meta = metadata(book, chs[0], cfg, privacy)
    chapter_range = f"{fields['first']}-{fields['last']}"
    group_title = cfg.get("group_titles", {}).get(chapter_range, cfg["group_title"])
    meta["snippet"]["title"] = group_title.format(**fields).replace("<", "").replace(">", "")[:100]
    meta["snippet"]["description"] = cfg["group_description"].format(**fields)[:5000]
    return meta


def clock(seconds):
    t = int(seconds)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def mp4_path(slug, n):
    return chapter_dir(slug, n) / "out" / f"chuong-{n:04d}.mp4"


def mp4_seconds(path):
    info = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True).stderr
    h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info).groups()
    return int(h) * 3600 + int(m) * 60 + float(sec)


def shift_srt(text, offset, first_index):
    """Move every cue of an srt by offset seconds and renumber from first_index."""
    def moved(m):
        h, mi, sec, ms = map(int, m.groups())
        return stamp(h * 3600 + mi * 60 + sec + ms / 1000 + offset)
    cues = [c for c in text.strip().split("\n\n") if c.strip()]
    out = []
    for i, cue in enumerate(cues):
        lines = cue.split("\n")
        lines[0] = str(first_index + i)
        lines[1] = re.sub(r"(\d+):(\d+):(\d+),(\d+)", moved, lines[1])
        out.append("\n".join(lines))
    return out


def build_group(slug, chs, starts):
    """Join the chapters' mp4s (stream copy: seconds, no quality loss) and their srts."""
    folder = story_dir(slug) / "groups"
    folder.mkdir(exist_ok=True)
    name = f"chuong-{chs[0]['n']:04d}-{chs[-1]['n']:04d}"
    mp4, srt, listing = folder / f"{name}.mp4", folder / f"{name}.srt", folder / f"{name}.txt"
    cues = []
    for ch, t in zip(chs, starts):
        part = chapter_dir(slug, ch["n"]) / "out" / f"chuong-{ch['n']:04d}.srt"
        if part.exists():
            cues += shift_srt(part.read_text(encoding="utf-8"), t, len(cues) + 1)
    srt.write_text("\n\n".join(cues) + "\n", encoding="utf-8")
    if not chs[0].get("youtube_id"):
        listing.write_text("".join(f"file '{mp4_path(slug, ch['n'])}'\n" for ch in chs), encoding="utf-8")
        ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(mp4))
        listing.unlink()
    return mp4, srt


def call(request):
    """Run one API request; a full daily quota stops the whole run cleanly."""
    from googleapiclient.errors import HttpError
    try:
        return request.execute()  # no retry here: a failed request waits for the next hourly run
    except HttpError as e:
        if daily_limit(e):
            raise QuotaExceeded from e
        raise


def pending_playlists(chs, cfg):
    dedicated_id = cfg.get("playlist_id")
    books_id = cfg.get("books_playlist_id")
    if not dedicated_id and any(
        any(playlist_id != books_id for playlist_id in ch.get("youtube_playlist_ids", []))
        for ch in chs
    ):
        return []
    target = dedicated_id or books_id
    return [target] if target and any(target not in ch.get("youtube_playlist_ids", []) for ch in chs) else []


def playlist_pages(list_request, **kwargs):
    while True:
        response = call(list_request(maxResults=50, **kwargs))
        yield from response["items"]
        page_token = response.get("nextPageToken")
        if not page_token:
            return
        kwargs["pageToken"] = page_token


def other_channel_playlist(yt, video_id, books_id):
    for playlist in playlist_pages(yt.playlists().list, part="id", mine=True):
        playlist_id = playlist["id"]
        if playlist_id != books_id and call(yt.playlistItems().list(
            part="id", playlistId=playlist_id, videoId=video_id, maxResults=1
        ))["items"]:
            return playlist_id
    return None


def has_books_and_dedicated_target(chs, cfg):
    books_id = cfg.get("books_playlist_id")
    dedicated_id = cfg.get("playlist_id")
    return bool(books_id and dedicated_id and books_id != dedicated_id and any(
        books_id in ch.get("youtube_playlist_ids", []) for ch in chs
    ))


def remove_from_playlist(yt, playlist_id, video_id):
    entries = list(playlist_pages(yt.playlistItems().list, part="id",
                                  playlistId=playlist_id, videoId=video_id))
    for entry in entries:
        call(yt.playlistItems().delete(id=entry["id"]))


def upload_subtitles(yt, video_id, srt):
    from googleapiclient.http import MediaFileUpload

    return call(yt.captions().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "language": "vi", "name": "Tiếng Việt"}},
        media_body=MediaFileUpload(str(srt), mimetype="application/octet-stream"),
    ))


def upload_video(yt, slug, book, chs, starts, cfg, privacy):
    """One YouTube video for chs: a single chapter, or a group joined into one file."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    ch, label = chs[0], label_of(chs)
    book_path = story_dir(slug) / "book.json"
    if len(chs) == 1:
        out = chapter_dir(slug, ch["n"]) / "out"
        mp4, srt = out / f"chuong-{ch['n']:04d}.mp4", out / f"chuong-{ch['n']:04d}.srt"
        meta = metadata(book, ch, cfg, privacy)
    else:
        mp4, srt = build_group(slug, chs, starts)
        meta = group_metadata(book, chs, starts, cfg, privacy)

    def mark(key, value):  # every chapter of the video carries the video's state
        for c in chs:
            c[key] = value

    existing_video = bool(ch.get("youtube_id"))
    if not existing_video:
        media = MediaFileUpload(str(mp4), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = yt.videos().insert(part="snippet,status", body=meta, media_body=media)
        response = None
        try:
            while response is None:
                progress, response = request.next_chunk()
                if progress:
                    print(f"\r  [{label}] uploading {progress.progress() * 100:3.0f}%", end="", flush=True)
        except HttpError as e:
            if daily_limit(e):
                raise QuotaExceeded from e
            raise
        mark("youtube_id", response["id"])
        if len(chs) > 1:
            for c, t in zip(chs, starts):
                c["youtube_start"] = round(t, 1)
        save_json(book_path, book)  # saved at once: a crash never uploads twice
        print(f"\r  [{label}] uploaded: https://youtu.be/{ch['youtube_id']}")
    vid = ch["youtube_id"]

    if srt.exists() and not ch.get("youtube_captions"):
        upload_subtitles(yt, vid, srt)
        mark("youtube_captions", True)
        save_json(book_path, book)
        print(f"  [{label}] subtitles added")

    cover = find_cover(slug)
    if not ch.get("youtube_thumbnail"):
        try:
            call(yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(cover), mimetype="image/jpeg" if cover.suffix == ".jpg" else "image/png")))
            mark("youtube_thumbnail", True)
            save_json(book_path, book)
        except HttpError as e:  # custom thumbnails need a phone-verified channel
            print(f"  [{label}] thumbnail skipped ({e.resp.status}): verify the channel at youtube.com/verify")

    books_id = cfg.get("books_playlist_id")
    moving_from_books = has_books_and_dedicated_target(chs, cfg)
    targets = [cfg["playlist_id"]] if moving_from_books else pending_playlists(chs, cfg)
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
        save_json(book_path, book)

    mark("status", "uploaded")
    save_json(book_path, book)
    if len(chs) > 1:  # the joined files were only for the upload; the chapter mp4s stay
        mp4.unlink(missing_ok=True)
        srt.unlink(missing_ok=True)


def label_of(chs):
    return f"{chs[0]['n']:04d}" if len(chs) == 1 else f"{chs[0]['n']:04d}-{chs[-1]['n']:04d}"


def long_uploads_allowed(yt):
    status = call(yt.channels().list(part="status", mine=True))["items"][0]["status"]
    return status.get("longUploadsStatus") == "allowed"


def create_playlist(name, privacy, slug=None):
    """Find the channel's playlist with this name, or create it; save its id in config/youtube.json:
    as stories.<slug>.playlist_id when a slug is given (that story only), else as playlist_id."""
    yt = login()
    found = call(yt.playlists().list(part="snippet", mine=True, maxResults=50))
    playlist = next((p for p in found.get("items", []) if p["snippet"]["title"] == name), None)
    if playlist:
        print(f"Playlist {name!r} already exists")
    else:
        playlist = call(yt.playlists().insert(part="snippet,status", body={
            "snippet": {"title": name, "defaultLanguage": "vi"}, "status": {"privacyStatus": privacy}}))
        print(f"Created playlist {name!r} ({privacy})")
    raw = load_json(CONFIG / "youtube.json")
    if slug:
        raw.setdefault("stories", {}).setdefault(slug, {})["playlist_id"] = playlist["id"]
    else:
        raw["playlist_id"] = playlist["id"]
    save_json(CONFIG / "youtube.json", raw)
    where = f"stories.{slug}.playlist_id" if slug else "playlist_id"
    print(f"https://www.youtube.com/playlist?list={playlist['id']}  (saved as {where} in config/youtube.json)")


def run(slug, chapters, privacy=None, dry_run=False, group=None):
    """Upload the chapters as one video, or as videos of `group` chapters each."""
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
        elif (all(c.get("status") == "uploaded" and c.get("youtube_thumbnail") for c in chs)
              and not pending_playlists(chs, cfg) and not has_books_and_dedicated_target(chs, cfg)):
            print(f"  [{label}] already on YouTube: https://youtu.be/{chs[0]['youtube_id']}")
        elif missing and not chs[0].get("youtube_id"):
            print(f"  [{label}] no mp4 for chapter(s) {missing[:5]}: run txt_to_youtube.py, "
                  f"or  run.py {slug} --chapters {chapters[0]}-{chapters[-1]} --video-only  first")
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
            save_json(story_dir(slug) / "book.json", book)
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
