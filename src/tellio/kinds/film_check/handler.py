from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmCheck(FilmHandler):
    kind = "film_check"
    operation = staticmethod(OPERATIONS[kind])
