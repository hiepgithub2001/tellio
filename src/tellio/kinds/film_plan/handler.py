from tellio.film.handler import FilmHandler, OPERATIONS
from tellio.kernel.registry import register


@register
class FilmPlan(FilmHandler):
    kind = "film_plan"
    operation = staticmethod(OPERATIONS[kind])
