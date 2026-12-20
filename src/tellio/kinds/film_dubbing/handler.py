"""A Vietnamese voice-over track for a film, from its Vietnamese subtitle.
Payload: {film, audio?, srt?}. Voicing runs on the GPU PC under this job's lock;
a rerun reuses the voiced lines and replaces the track."""

from tellio.adapters import gpu
from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.kinds._command import flags, need, run_module

__all__ = ["FilmDubbing"]


@register
class FilmDubbing(Handler):
    kind = "film_dubbing"

    def lock(self, job):
        return gpu.job_lock(self.kind, job.id)

    def can_start(self, job):
        if not gpu.lock_free(self.lock(job)):
            return "an earlier run of this job still holds its GPU lock"
        return None

    def run(self, job, ctx, runner=run_module):
        try:
            need(job.payload, "film")
        except ValueError as e:
            return Fatal(str(e))
        p = job.payload
        runner("tellio.kinds.film_dubbing.pipeline", [p["film"], *flags(p, ["audio", "srt"])],
               env={"TELLIO_GPU_LOCK": self.lock(job)})
        return Done()
