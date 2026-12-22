"""YouTube authentication and API operations."""

import os
import json
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

from tellio.adapters.config import CONFIG, ROOT
from tellio.adapters.storage import load_json, save_json

SECRETS = ROOT / "secrets"
CLIENT = SECRETS / "youtube_client.json"
TOKEN = SECRETS / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.force-ssl"]  # force-ssl: captions, playlists
REDIRECT = "http://localhost:8765/"


UPLOAD_LOCK = ROOT / "state" / "youtube-upload.lock"


@contextmanager
def upload_lock():
    """One upload at a time: youtube_upload jobs and the manual upload commands share it.
    Yields False when another upload holds it."""
    import fcntl
    UPLOAD_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with UPLOAD_LOCK.open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


class QuotaExceeded(Exception):
    pass


class UploadUncertain(Exception):
    """A resumable upload might have completed; do not create a second video."""


@dataclass
class UploadSession:
    uri: str | None
    size: int | None
    mtime_ns: int | None
    remember: Callable[[str, int, int], None]
    completed: Callable[[str], None]


def prepare_resumable(request, video, session):
    """Persist the upload URL before sending bytes and query its offset after a restart."""
    from googleapiclient.errors import HttpError

    if session.uri and not video.is_file():
        raise UploadUncertain("The file for an existing upload session is missing.")
    stat = video.stat()
    if session.uri:
        if (stat.st_size, stat.st_mtime_ns) != (session.size, session.mtime_ns):
            raise UploadUncertain("The file changed during an existing upload session.")
        request.resumable_uri = session.uri
        headers = {"Content-Range": f"bytes */{stat.st_size}", "Content-Length": "0"}
        response, body = request.http.request(session.uri, "PUT", headers=headers)
        if response.status in (200, 201):
            return json.loads(body)
        if response.status in (404, 410):
            raise UploadUncertain("The upload session expired. Verify the video on YouTube before retrying.")
        if response.status != 308:
            raise HttpError(response, body)
        uploaded_range = response.get("range")
        request.resumable_progress = int(uploaded_range.rsplit("-", 1)[1]) + 1 if uploaded_range else 0
    else:
        headers = dict(request.headers)
        headers.update({"X-Upload-Content-Type": request.resumable.mimetype(),
                        "X-Upload-Content-Length": str(stat.st_size), "content-length": str(request.body_size)})
        response, body = request.http.request(request.uri, method=request.method, body=request.body, headers=headers)
        if response.status != 200 or not response.get("location"):
            raise HttpError(response, body)
        request.resumable_uri = response["location"]
        session.remember(request.resumable_uri, stat.st_size, stat.st_mtime_ns)
    return None


def daily_limit(e):
    """The API's daily quota (403 quotaExceeded) or YouTube's own cap on videos a channel
    may upload per day (400 uploadLimitExceeded): both mean "try again tomorrow"."""
    return b"quotaExceeded" in e.content or b"uploadLimitExceeded" in e.content


def login(interactive=True):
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
        if not interactive:
            raise RuntimeError("YouTube authentication needs attention. Run `tellio upload <slug> --login` by hand.")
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
    temporary = TOKEN.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(creds.to_json())
    temporary.chmod(0o600)
    temporary.replace(TOKEN)
    return build("youtube", "v3", credentials=creds)


def call(request):
    """Run one API request; a full daily quota stops the whole run cleanly."""
    from googleapiclient.errors import HttpError
    try:
        return request.execute()  # no retry here: a failed request waits for the next hourly run
    except HttpError as e:
        if daily_limit(e):
            raise QuotaExceeded from e
        raise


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


def remove_from_playlist(yt, playlist_id, video_id):
    entries = list(playlist_pages(yt.playlistItems().list, part="id",
                                  playlistId=playlist_id, videoId=video_id))
    for entry in entries:
        call(yt.playlistItems().delete(id=entry["id"]))


def add_subtitles(yt, video_id, srt, sent, remember):
    """Subtitles once, without a 50-unit captions.list on a first try. sent: an earlier try sent them and
    may have made the track before it failed (a timeout, a crash), so look for it first. remember(True)
    is kept before sending; remember(None) when the quota refused the call, as then nothing was made."""
    if not sent:
        remember(True)
    try:
        return upload_subtitles(yt, video_id, srt, check_existing=bool(sent))
    except QuotaExceeded:
        if not sent:
            remember(None)
        raise


def upload_subtitles(yt, video_id, srt, check_existing=False):
    from googleapiclient.http import MediaFileUpload

    if check_existing:
        tracks = call(yt.captions().list(part="snippet", videoId=video_id))["items"]
        for track in tracks:
            if track["snippet"].get("language") == "vi" and track["snippet"].get("name") == "Tiếng Việt":
                return track
    return call(yt.captions().insert(
        part="snippet",
        body={"snippet": {"videoId": video_id, "language": "vi", "name": "Tiếng Việt"}},
        media_body=MediaFileUpload(str(srt), mimetype="application/octet-stream"),
    ))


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
