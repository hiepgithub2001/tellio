"""Upload an AI film episode's final export to YouTube: public, with Vietnamese subtitles, into the playlist
picked on the review page (an existing one, or a new one by name), with a description (summary and cast),
tags and the episode's first approved still as thumbnail. Payload: {film: true, story, episode, version,
playlist_id | playlist_name}. Checkpoint: playlist_id, the resumable session, youtube_id, youtube_captions,
youtube_thumbnail, youtube_playlist. A rerun never starts a second video."""

import re

from tellio.adapters import youtube
from tellio.adapters.storage import load_json, story_dir
from tellio.adapters.youtube import QuotaExceeded, UploadSession, call, prepare_resumable, upload_subtitles
from tellio.film.project import Project, save
from tellio.kernel.job import Done

SESSION = ("upload_uri", "upload_size", "upload_mtime_ns")


def title(project):
    """"Quan Khí – Tập 1: Gạch đập vào đầu" from the book title and the screenplay's "Chương 1 — …" title."""
    book = load_json(story_dir(project.story) / "book.json")["title"]
    episode = project.plan()["title"].split("—", 1)[-1].strip()
    return f"{book} – Tập {int(project.episode)}: {episode}"[:100].replace("<", "").replace(">", "")


def summary(project, srt):
    """The screenplay's Vietnamese teaser (summary_vi), or else the opening narration from the subtitles."""
    text = project.plan().get("summary_vi", "").strip()
    if not text and srt.is_file():
        cue = srt.read_text(encoding="utf-8").strip().split("\n\n")[0].splitlines()
        text = " ".join(line for line in cue if line.strip() and "-->" not in line and not line.strip().isdigit())
    return text


def metadata(project, srt):
    name = title(project)
    book = load_json(story_dir(project.story) / "book.json")["title"]
    cast = [a.get("name", a["id"]) for a in project.plan()["assets"] if a["category"] == "characters"]
    tag = re.sub(r"\W", "", book)
    parts = [name, summary(project, srt),
             "Nhân vật: " + ", ".join(cast) + "." if cast else "",
             f"Phim AI chuyển thể từ truyện {book}. Hình ảnh và giọng nói được tạo bằng AI; có phụ đề tiếng Việt.",
             f"#phimAI #{tag} #phimlongtieng"]
    tags = list(dict.fromkeys([book, *cast, "phim AI", "phim lồng tiếng", "phim Trung Quốc", "truyện quan trường"]))
    while sum(len(t) + 2 for t in tags) > 480:   # YouTube allows 500 characters of tags
        tags.pop()
    return {"snippet": {"title": name, "description": "\n\n".join(filter(None, parts))[:5000].replace("<", "").replace(">", ""),
                        "tags": tags, "categoryId": "24",
                        "defaultLanguage": "vi", "defaultAudioLanguage": "vi"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}}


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


def playlists(yt):
    """The channel's playlists, for the review page's picker."""
    return [{"id": p["id"], "title": p["snippet"]["title"]}
            for p in youtube.playlist_pages(yt.playlists().list, part="snippet", mine=True)]


def upload(job, ctx, client):
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    p, cp = job.payload, job.checkpoint
    project = Project.from_payload(p)
    directory = project.export_dir(p["version"])
    video, srt = directory / "episode.mp4", directory / "episode.srt"
    if not srt.is_file():
        raise FileNotFoundError("The episode subtitles are missing: rebuild the export")
    yt = client(interactive=False)
    playlist_id = cp.get("playlist_id") or p.get("playlist_id")
    if not playlist_id:
        name = p["playlist_name"]
        found = next((x for x in playlists(yt) if x["title"] == name), None)
        playlist_id = found["id"] if found else call(yt.playlists().insert(part="snippet,status", body={
            "snippet": {"title": name, "defaultLanguage": "vi"}, "status": {"privacyStatus": "public"}}))["id"]
        ctx.save(playlist_id=playlist_id)
    if not cp.get("youtube_id"):
        if not video.is_file():
            raise FileNotFoundError("The final episode video is missing")
        media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = yt.videos().insert(part="snippet,status", body=metadata(project, srt), media_body=media)
        session = UploadSession(cp.get("upload_uri"), cp.get("upload_size"), cp.get("upload_mtime_ns"),
                                lambda uri, size, mtime: ctx.save(upload_uri=uri, upload_size=size, upload_mtime_ns=mtime),
                                lambda video_id: ctx.save(youtube_id=video_id, **dict.fromkeys(SESSION)))
        try:
            response = prepare_resumable(request, video, session)
            while response is None:
                _, response = request.next_chunk()
        except HttpError as error:
            if youtube.daily_limit(error):
                raise QuotaExceeded from error
            raise
        session.completed(response["id"])
    video_id = cp["youtube_id"]
    if not cp.get("youtube_captions"):
        if not srt.is_file():
            raise FileNotFoundError("The episode subtitles are missing: rebuild the export")
        upload_subtitles(yt, video_id, srt, check_existing=True)
        ctx.save(youtube_captions=True)
    if not cp.get("youtube_thumbnail"):
        image = thumbnail(project, directory / "thumbnail.jpg")
        if image:
            try:
                call(yt.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(image), mimetype="image/jpeg")))
            except HttpError as error:
                if error.resp.status != 403:   # 403: custom thumbnails need a phone-verified channel
                    raise
        ctx.save(youtube_thumbnail=True)
    if not cp.get("youtube_playlist"):
        if not call(yt.playlistItems().list(part="id", playlistId=playlist_id, videoId=video_id, maxResults=1))["items"]:
            call(yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}))
        ctx.save(youtube_playlist=True)
    with project.lock():
        state = project.state()
        if (state.get("export") or {}).get("version") == p["version"]:
            state["export"]["youtube_id"] = video_id
            save(project.folder / "episode.json", state)
    return Done()
