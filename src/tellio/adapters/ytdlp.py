"""YouTube read through yt-dlp: playlists, titles, subtitles and audio. Uploads are in adapters/youtube."""

from urllib.parse import parse_qs, urlparse


class DownloadFailed(Exception):
    """yt-dlp could not download (YouTube sometimes answers 403 for a while)."""


def _ydl(options):
    import yt_dlp  # loaded only when used: the tests and the GPU PC's whisper venv do without it
    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True, **options})


def watch_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def playlist(url):
    """(title, [(video id, video title)]). A link to one video of the playlist works too."""
    list_id = parse_qs(urlparse(url).query).get("list")
    if list_id:
        url = f"https://www.youtube.com/playlist?list={list_id[0]}"
    with _ydl({"extract_flat": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    return info.get("title") or "", [(e["id"], e.get("title") or e["id"]) for e in info["entries"] if e]


def video(url):
    """(video id, video title) without downloading anything."""
    with _ydl({}) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
    return info["id"], info.get("title") or info["id"]


def subtitles(video_id, template, lang="vi"):
    """Write the video's subtitles (its own, else YouTube's automatic ones) as vtt to template."""
    with _ydl({"skip_download": True, "writesubtitles": True, "writeautomaticsub": True,
               "subtitleslangs": [lang], "subtitlesformat": "vtt", "outtmpl": template}) as ydl:
        ydl.download([watch_url(video_id)])


def audio(video_id, template):
    """Download the video's best audio to template; DownloadFailed when YouTube refuses."""
    import yt_dlp
    try:
        with _ydl({"format": "bestaudio", "retries": 10, "fragment_retries": 10, "outtmpl": template}) as ydl:
            ydl.download([watch_url(video_id)])
    except yt_dlp.utils.DownloadError as e:
        raise DownloadFailed(str(e)) from e
