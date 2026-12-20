"""A YouTube reading becomes a story.
Payload: {playlist: url, slug?, title?, reverse?} or {video: url, slug?, title?}."""

from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.kinds._command import flags, run_module

__all__ = ["FetchYoutube"]


@register
class FetchYoutube(Handler):
    kind = "fetch_youtube"

    def run(self, job, ctx, runner=run_module):
        p = job.payload
        if bool(p.get("playlist")) == bool(p.get("video")):
            return Fatal("payload needs one of playlist or video")
        if p.get("playlist"):
            runner("tellio.kinds.fetch_youtube.playlist", [p["playlist"], *flags(p, ["slug", "title", "reverse"])])
        else:
            runner("tellio.kinds.fetch_youtube.video", [p["video"], *flags(p, ["slug", "title"])])
        return Done()
