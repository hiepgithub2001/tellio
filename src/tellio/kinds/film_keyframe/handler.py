from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmKeyframe(FilmHandler):
    kind = "film_keyframe"
    operation = staticmethod(OPERATIONS[kind])
