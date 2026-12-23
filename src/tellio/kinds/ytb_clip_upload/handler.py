"""ytb_clip_upload: put one chapter group's video (or a film episode's) on YouTube through the API, with its
title and description. The playlist, thumbnail and subtitles are the follow-up ytb_metadata_upload job's,
through YouTube Studio (no API quota). Payload: {story, chapters: [n, ...]} or a film's (see ytb_clip_upload/film.py).
Checkpoint: upload_uri, upload_size, upload_mtime_ns (a resumable session), youtube_id (the video exists),
duration. A rerun never starts a second video: it resumes the session, or is done once the video exists.
A spent API quota pauses every ytb_clip_upload job for cooldown_after_quota_h."""

from functools import partial

from tellio.adapters import youtube
from tellio.adapters.storage import save_chapters
from tellio.adapters.youtube import QuotaExceeded, UploadSession, UploadUncertain
from tellio.kernel.clock import now
from tellio.kernel.job import Cooldown, Done, Fatal, Retry
from tellio.kernel.registry import Handler, register
from tellio.shared.video import ready, srt_path
from tellio.kinds.ytb_clip_upload import uploader
from tellio.kinds.ytb_clip_upload.metadata import clip_complete, youtube_config
from tellio.shared.upload import load_video, starts_of

__all__ = ["ClipUpload"]

SESSION = ("upload_uri", "upload_size", "upload_mtime_ns")


@register
class ClipUpload(Handler):
    kind = "ytb_clip_upload"

    def run(self, job, ctx, client=youtube.login):
        story, numbers = job.payload.get("story"), job.payload.get("chapters")
        if job.payload.get("film"):   # an AI film episode, from the review page's "Upload to YouTube"
            from tellio.kinds.ytb_clip_upload import film
            upload = partial(film.upload_clip, job, ctx, client)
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
            if clip_complete(chapters, cfg):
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
                              session=session, strict_metadata=True, with_metadata=False)
        if not clip_complete(chapters, cfg):
            raise RuntimeError("The upload ended without a video id.")
        return Done()
