from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmVoice(FilmHandler):
    kind = "film_voice"
    operation = staticmethod(OPERATIONS[kind])
