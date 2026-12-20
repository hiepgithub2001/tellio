"""Import a text-based PDF as a new story. Payload: {pdf, slug, title?, bookmark_level?, deep_work_layout?}."""

from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register
from tellio.kinds._command import flags, need, run_module

__all__ = ["ImportPdf"]


@register
class ImportPdf(Handler):
    kind = "import_pdf"

    def run(self, job, ctx, runner=run_module):
        try:
            need(job.payload, "pdf", "slug")
        except ValueError as e:
            return Fatal(str(e))
        p = job.payload
        runner("tellio.kinds.import_pdf.pdf",
               [p["pdf"], *flags(p, ["slug", "title", "bookmark_level", "deep_work_layout"])])
        return Done()
