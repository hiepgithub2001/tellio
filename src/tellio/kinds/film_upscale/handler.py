from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmUpscale(FilmHandler):
    kind = "film_upscale"
    operation = staticmethod(OPERATIONS[kind])
