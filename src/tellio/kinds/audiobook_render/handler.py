"""clean → split → voice → join → package for one chapter group, on the GPU PC.
Payload: {story, chapters: [n, ...]}. A rerun keeps finished voice clips and rewrites the
chapter files; chapters that already have their video and subtitle are not rendered again."""

from tellio.adapters import gpu
from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.shared.video import ready

__all__ = ["AudiobookRender"]


@register
class AudiobookRender(Handler):
    kind = "audiobook_render"

    def can_start(self, job):
        p = job.payload
        if not gpu.task_idle(p["story"], p["chapters"]):
            return "an earlier render of these chapters still holds its GPU lock"
        return None

    def run(self, job, ctx, render=gpu.render_task):
        p = job.payload
        if not p.get("story") or not p.get("chapters"):
            return Fatal("payload needs story and chapters")
        if not ready(p["story"], p["chapters"]):
            render(p["story"], p["chapters"])
        if not ready(p["story"], p["chapters"]):
            raise RuntimeError("Some chapter videos or subtitles are missing after rendering.")
        return Done()
