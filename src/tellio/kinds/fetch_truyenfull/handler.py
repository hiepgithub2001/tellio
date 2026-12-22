"""Download new chapters of a story from truyenfull. Payload: {url, slug, all?, max?, delay?, workers?, refetch?}."""

from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.kinds._command import flags, need, run_module

__all__ = ["FetchTruyenfull"]


@register
class FetchTruyenfull(Handler):
    kind = "fetch_truyenfull"

    def run(self, job, ctx, runner=run_module):
        try:
            need(job.payload, "url", "slug")
        except ValueError as e:
            return Fatal(str(e))
        p = job.payload
        runner("tellio.kinds.fetch_truyenfull.truyenfull", [p["url"], p["slug"], *flags(p, ["all", "max", "delay", "workers", "refetch"])])
        return Done()
