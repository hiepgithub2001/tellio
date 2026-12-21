"""Upload one chapter group to YouTube, then its subtitles, thumbnail and playlists.
Payload: {story, chapters: [n, ...]}. Checkpoint: upload_uri, upload_size, upload_mtime_ns
(a resumable session), youtube_id (the video exists), duration. A rerun never starts a second
video: it resumes the session, or adds only what the existing video still lacks."""

from functools import partial

from tellio.adapters import youtube
from tellio.adapters.storage import load_json, save_chapters, story_dir
from tellio.adapters.youtube import QuotaExceeded, UploadSession, UploadUncertain
from tellio.kernel.clock import now
from tellio.kernel.job import Cooldown, Done, Fatal, Retry
from tellio.kernel.registry import Handler, register
from tellio.shared.video import mp4_path, mp4_seconds, ready, srt_path
from tellio.kinds.youtube_upload import uploader
from tellio.kinds.youtube_upload.metadata import metadata_complete, youtube_config

__all__ = ["YoutubeUpload"]

SESSION = ("upload_uri", "upload_size", "upload_mtime_ns")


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


@register
class YoutubeUpload(Handler):
    kind = "youtube_upload"

    def run(self, job, ctx, client=youtube.login):
        story, numbers = job.payload.get("story"), job.payload.get("chapters")
        if job.payload.get("film"):   # an AI film episode, from the review page's "Upload to YouTube"
            from tellio.kinds.youtube_upload import film
            upload = partial(film.upload, job, ctx, client)
        elif not story or not numbers:
            return Fatal("payload needs story and chapters")
        else:
            upload = partial(self._upload, job, ctx, story, numbers, client)
        with youtube.upload_lock() as locked:
            if not locked:
                return Retry(now() + 10 * 60, "another upload is running")
            try:
                return upload()
            except QuotaExceeded as e:
                hours = self.config.get("cooldown_after_quota_h", 2)
                return Cooldown(now() + hours * 3600, self._message(job, e.__cause__ or e))
            except UploadUncertain as e:
                return Fatal(self._message(job, e) + " Check YouTube, then run tellio jobs resolve.")
            except (Exception, SystemExit) as e:
                delay = self.config.get("retry_after_min", 120) * 60
                return Retry(now() + delay, self._message(job, e))

    @staticmethod
    def _message(job, error):
        text = str(error) or type(error).__name__
        uri = job.checkpoint.get("upload_uri")
        return text.replace(uri, "[upload session]") if uri else text

    def _upload(self, job, ctx, story, numbers, client):
        cp = job.checkpoint
        book, chapters, video_id = load_video(story, numbers, cp.get("youtube_id"))
        cfg = youtube_config(story)
        if video_id:
            if cp.get("youtube_id") != video_id or cp.get("upload_uri"):
                ctx.save(youtube_id=video_id, **dict.fromkeys(SESSION))
            for chapter in chapters:
                chapter["youtube_id"] = video_id
            save_chapters(story, chapters)   # book.json catches up after a crash before it was written
            if metadata_complete(chapters, cfg):
                for chapter in chapters:
                    chapter["status"] = "uploaded"
                save_chapters(story, chapters)
                return Done()
        elif not ready(story, numbers):
            if cp.get("upload_uri"):
                raise UploadUncertain("Rendered files for a resumable upload are missing.")
            return Fatal("Rendered files are missing. Add an audiobook_render job, then run tellio jobs retry.")

        if not all(c.get("youtube_captions") for c in chapters):
            subtitles = [srt_path(story, n) for n in numbers]
            if any(not path.is_file() or path.stat().st_size == 0 for path in subtitles):
                raise RuntimeError("One or more chapter subtitle files are missing.")

        starts, duration = starts_of(story, numbers, chapters, bool(video_id), cp.get("duration"))
        if duration is not None and duration != cp.get("duration"):
            ctx.save(duration=duration)
        if video_id and len(chapters) > 1:
            for chapter, start in zip(chapters, starts):
                chapter["youtube_start"] = round(start, 1)
            save_chapters(story, chapters)

        yt = client(interactive=False)
        if not video_id and duration and duration > uploader.SHORT_LIMIT and not youtube.long_uploads_allowed(yt):
            raise RuntimeError("This channel does not allow long uploads.")

        session = UploadSession(
            None if video_id else cp.get("upload_uri"), cp.get("upload_size"), cp.get("upload_mtime_ns"),
            lambda uri, size, mtime: ctx.save(upload_uri=uri, upload_size=size, upload_mtime_ns=mtime),
            lambda uploaded_id: ctx.save(youtube_id=uploaded_id, **dict.fromkeys(SESSION)))
        uploader.upload_video(yt, story, book, chapters, starts, cfg, cfg["privacy"],
                              session=session, strict_metadata=True)
        if not metadata_complete(chapters, cfg):
            raise RuntimeError("Video metadata is incomplete.")
        return Done()
