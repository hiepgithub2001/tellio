"""ytb_metadata_upload: after its ytb_clip_upload job (in depends_on) put the video on YouTube, set the
thumbnail and Vietnamese subtitles, and a film episode's playlist, through YouTube Studio in the Chrome of
workflows/youtube/start-studio-browser.sh. Studio spends no API quota, so these jobs never wait for it.
Payload: the clip job's. Checkpoint (a film): youtube_thumbnail, youtube_playlist, youtube_captions;
an audiobook's progress is on its chapters in book.json. Every step is safe to repeat."""

from tellio.kernel.clock import now
from tellio.kernel.job import Done, Fatal, Retry
from tellio.kernel.registry import Handler, register
from tellio.kinds.ytb_metadata_upload import studio
from tellio.shared.upload import load_video, starts_of, youtube_config

__all__ = ["MetadataUpload", "CLIP"]

CLIP = "ytb_clip_upload"


@register
class MetadataUpload(Handler):
    kind = "ytb_metadata_upload"

    def run(self, job, ctx):
        clips = [d for d in (ctx.store.get(i) for i in job.depends_on) if d and d.kind == CLIP]
        if len(clips) != 1:
            return Fatal(f"needs exactly one {CLIP} job in depends_on")
        try:
            if job.payload.get("film"):
                return studio.film(job, ctx, clips[0])
            return self._audiobook(job, clips[0])
        except Exception as e:   # Studio not reachable, signed out or changed: look, then retry
            return Retry(now() + self.config.get("retry_after_min", 30) * 60, str(e) or type(e).__name__)

    @staticmethod
    def _audiobook(job, clip):
        story, numbers = job.payload.get("story"), job.payload.get("chapters")
        if not story or not numbers:
            return Fatal("payload needs story and chapters")
        _, chapters, video_id = load_video(story, numbers, clip.checkpoint.get("youtube_id"))
        if not video_id:
            return Fatal(f"Job {clip.id} finished without a video: retry it first.")
        for chapter in chapters:
            chapter["youtube_id"] = video_id
        starts, _ = starts_of(story, numbers, chapters, True, clip.checkpoint.get("duration"))
        studio.audiobook(story, chapters, starts, youtube_config(story))
        return Done()
