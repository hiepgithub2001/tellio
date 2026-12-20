from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmClip(FilmHandler):
    kind = "film_clip"
    operation = staticmethod(OPERATIONS[kind])
