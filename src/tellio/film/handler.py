"""Common film handler outcome and validation logic."""

from tellio.adapters import comfyui
from tellio.adapters.config import load_config
from tellio.film import assembly, generation, planning, review
from tellio.film.project import Project
from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler


class FilmHandler(Handler):
    def can_start(self, job):
        if self.kind in ("film_reference", "film_keyframe", "film_clip") and not comfyui.available(load_config("film.json")["comfy_port"]):
            return "ComfyUI is not ready on the GPU PC"
        return None

    def run(self, job, ctx):
        try:
            project = Project.from_payload(job.payload)
            self.operation(project, job, ctx)
            return Done()
        except (ValueError, KeyError, FileNotFoundError, StopIteration) as error:
            return Fatal(str(error))
        except Exception as error:
            if job.attempts >= 3:
                return Fatal(f"Film operation failed after {job.attempts} attempts: {error}")
            raise


def plan(project, job, ctx):
    revision = job.payload["version"]
    fingerprint = planning.build(project, revision)
    with project.lock():
        review.sync(project, ctx.store)
    ctx.save(stage="planned", output=project.relative(project.plan_dir(revision) / "episode.json"), input_hash=fingerprint)


OPERATIONS = {
    "film_plan": plan, "film_reference": generation.reference, "film_voice": generation.voice,
    "film_keyframe": generation.keyframe, "film_clip": generation.clip,
    "film_check": assembly.check, "film_merge": assembly.merge,
}
