"""
SPORTS ARE A LIST, EVERYWHERE. The one place that says what a ``sports`` list
means.

Categories, goals, equipment, exercises and Goatza routines each carry
``sports`` (M2M Sport):

  * empty = every sport;
  * several = shared by those sports.

A row COVERS a sport when its list is empty or includes it.

M2M rows are set after the save, so ``Model.clean()`` can't see them: the
admin forms, the import and the services call the cross-row checks here.
"""

from django.db.models import Exists, OuterRef


def sport_ids_of(row) -> set:
    """The row's sport ids (reads ``row.sports.all()``, so a prefetch is used)."""
    return {sport.id for sport in row.sports.all()}


def covers(row, sport_ids) -> bool:
    """
    The row covers at least one of ``sport_ids`` (an empty list on the row
    covers every sport). The Python twin of :func:`for_sports`.
    """
    own = sport_ids_of(row)
    if not own:
        return True
    return bool(own & set(sport_ids or ()))


def for_sports(queryset, sport_ids):
    """
    Rows with no sports, or any of ``sport_ids``.

    An EXISTS subquery, not a join: a row shared by two sports is listed once,
    and a cursor over the queryset stays stable.
    """
    field = queryset.model._meta.get_field("sports")
    through = field.remote_field.through
    source = field.m2m_field_name()
    target = field.m2m_reverse_field_name()

    any_sport = through.objects.filter(**{source: OuterRef("pk")})
    matching = any_sport.filter(**{f"{target}__in": list(sport_ids or ())})
    return queryset.filter(~Exists(any_sport) | Exists(matching))


def covers_all(container_sport_ids, needed_sport_ids) -> bool:
    """
    A row whose sports are ``container_sport_ids`` covers EVERY sport in
    ``needed_sport_ids``. "Every sport" (empty) is only covered by a row that
    is itself for every sport.

    The two cross-row rules:
      * an exercise's category must cover all the exercise's sports;
      * an official routine's every exercise must cover all its sports.
    """
    container = set(container_sport_ids or ())
    needed = set(needed_sport_ids or ())
    if not container:
        return True
    if not needed:
        return False
    return needed <= container


CATEGORY_MESSAGE = (
    "The category doesn't cover every sport of this exercise. Pick a category "
    "for those sports, or one for every sport."
)
ROUTINE_ITEM_MESSAGE = (
    "“{name}” doesn't cover every sport of this routine. Use drills for those "
    "sports, or change the routine's sports."
)
POSITION_MESSAGE = "Positions must belong to one of the exercise's sports."
