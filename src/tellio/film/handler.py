"""Common film handler outcome and validation logic."""

from tellio.adapters import comfyui, flow_browser, gpu
from tellio.adapters.config import load_config
from tellio.film import assembly, generation, planning, review, upscale
from tellio.film.project import Project
from tellio.kernel.clock import now
from tellio.kernel.job import Done, Fatal, Retry
from tellio.kernel.registry import Handler


class FilmHandler(Handler):
    def required_peak(self, job):
        if self.kind not in ("film_reference", "film_keyframe", "film_clip"):
            return self.peak
        if self.kind == "film_reference":
            try:   # an approved reference reused by a new episode is only recorded: no Flow, no GPU
                if generation.approved_reference(Project.from_payload(job.payload), job.payload):
                    return {}
            except (ValueError, KeyError, FileNotFoundError, StopIteration):
                pass   # the job itself reports a broken input
        routes = generation.generation_routes(job, load_config("film.json"))
        peak = dict(self.peak) if "local" in routes else {}
        if "flow" in routes:
            peak["flow_browser"] = 1
        return peak

    def can_start(self, job):
        if self.kind != "film_plan":
            try:
                project = Project.from_payload(job.payload)
                with project.lock():
                    if review.current_job_is_superseded(project, job):
                        return "Job belongs to a superseded revision or approval"
            except (ValueError, KeyError, FileNotFoundError, StopIteration):
                pass   # the job itself reports a broken input
        if self.kind == "film_keyframe" and "prompt" not in job.checkpoint:
            # A shot that continues another is drawn from that shot's approved picture: wait for it.
            try:
                project = Project.from_payload(job.payload)
                spec = project.spec(job.payload["scene"], job.payload["shot"], job.payload["version"])
                generation.continuity_still(project, job.payload["scene"], {"id": job.payload["shot"], **spec})
            except generation.Waiting as waiting:
                return str(waiting)
            except (ValueError, KeyError, FileNotFoundError, StopIteration):
                pass   # the job itself reports a broken input
        if self.kind in ("film_reference", "film_keyframe", "film_clip", "film_upscale"):
            cfg = load_config("film.json")
            if (self.kind == "film_upscale" or generation.uses_local(job, cfg)) and not comfyui.available(cfg["comfy_port"]):
                return "ComfyUI is not ready on the GPU PC"
        if self.kind == "film_voice" and not gpu.lock_free(gpu.RENDER_LOCK):
            return "The GPU voice rendering lock is occupied"
        return None

    def run(self, job, ctx):
        try:
            project = Project.from_payload(job.payload)
            self.operation(project, job, ctx)
            return Done()
        except generation.LocalFallback as error:
            return Retry(now(), f"Flow generation unavailable; queued local fallback: {error}")
        except generation.Waiting as error:   # approval was withdrawn after the dispatcher checked
            return Retry(now() + 600, str(error))
        except flow_browser.Busy as error:
            return Retry(now() + 60, str(error))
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
    "film_check": assembly.check, "film_merge": assembly.merge, "film_upscale": upscale.gpu_take,
}
