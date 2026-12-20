"""Transcribe the playlist's videos that have no Vietnamese subtitle, on the GPU PC.
Payload: {slug, url, videos?, model?}. Out of GPU memory (exit 3): run again with half the batch."""

from tellio.adapters import gpu
from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.kinds._command import flags, need

__all__ = ["WhisperSubtitles"]

OUT_OF_MEMORY = 3


@register
class WhisperSubtitles(Handler):
    kind = "whisper_subtitles"

    def lock(self, job):
        return gpu.job_lock(self.kind, job.id)

    def can_start(self, job):
        if not gpu.lock_free(self.lock(job)):
            return "an earlier run of this job still holds its GPU lock"
        return None

    def run(self, job, ctx, remote=gpu.run_module):
        try:
            need(job.payload, "slug", "url")
        except ValueError as e:
            return Fatal(str(e))
        p = job.payload
        batch = job.checkpoint.get("batch", self.config.get("batch", 8))
        while True:
            args = [p["slug"], p["url"], *flags(p, ["videos", "model"]), "--batch", batch]
            code = remote("tellio.kinds.whisper_subtitles.whisper", args, self.lock(job), python=self.config.get("python"),
                          path=self.config.get("path"), check=False)
            if code == 0:
                return Done()
            if code == OUT_OF_MEMORY and batch > 1:
                batch //= 2
                ctx.save(batch=batch)
                ctx.log(f"out of GPU memory: again with batch {batch}")
                continue
            raise RuntimeError(f"whisper exited with {code} (batch {batch})")
