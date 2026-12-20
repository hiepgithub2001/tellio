from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmReference(FilmHandler):
    kind = "film_reference"
    operation = staticmethod(OPERATIONS[kind])
