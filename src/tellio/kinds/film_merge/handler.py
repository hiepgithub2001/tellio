from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmMerge(FilmHandler):
    kind = "film_merge"
    operation = staticmethod(OPERATIONS[kind])
