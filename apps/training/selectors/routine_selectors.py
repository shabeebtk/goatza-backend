"""Reads for routines: the two lists, one routine, and home's suggestions."""

from django.db.models import F

from apps.training import catalog
from apps.training import sports as sport_rules
from apps.training.errors import ROUTINE_NOT_FOUND_MESSAGE, invalid, not_found
from apps.training.models import TrainingRoutine
from apps.training.selectors.common import routine_items_prefetch
from apps.training.serializers import routine_detail, routine_item, routine_spaces
from apps.training.services.access import has_pro_library, player_sports, primary_sport_id
from utils.validations import is_valid_uuid


def routine_queryset():
    return TrainingRoutine.objects.prefetch_related("sports", routine_items_prefetch())


def mine_queryset(user):
    return routine_queryset().filter(owner=user)


def official_queryset():
    return routine_queryset().filter(owner__isnull=True, is_published=True)


def routines_list(user, params) -> dict:
    """GET /training/routines?scope=mine|official&sport_id= → {results}."""
    scope = (params.get("scope") or "mine").strip()
    has_pro = has_pro_library(user)

    if scope == "mine":
        rows = mine_queryset(user).order_by(
            "folder", F("last_used_at").desc(nulls_last=True), "name", "id"
        )
    elif scope == "official":
        raw = (params.get("sport_id") or "").strip()
        if raw and not is_valid_uuid(raw):
            raise invalid("Choose a valid sport.", "sport_id")
        sport_id = raw or primary_sport_id(player_sports(user))
        rows = official_queryset()
        if sport_id:
            rows = sport_rules.for_sports(rows, [sport_id])
        rows = rows.order_by("order", "name", "id")
    else:
        raise invalid("Choose mine or official.", "scope")

    return {"results": [routine_item(row, has_pro=has_pro) for row in rows]}


def readable_routine(user, routine_id):
    """Their own, or an official published one; else not_found."""
    routine = (
        routine_queryset()
        .filter(id=routine_id)
        .filter(owner=user)
        .first()
    ) or (
        official_queryset().filter(id=routine_id).first()
    )
    if routine is None:
        raise not_found(ROUTINE_NOT_FOUND_MESSAGE)
    return routine


def routine_detail_payload(user, routine) -> dict:
    return routine_detail(routine, user=user, has_pro=has_pro_library(user))


def mine_recent(user, limit=5) -> list:
    has_pro = has_pro_library(user)
    rows = mine_queryset(user).order_by(
        F("last_used_at").desc(nulls_last=True), "-updated_at"
    )[:limit]
    return [routine_item(row, has_pro=has_pro) for row in rows]


def suggested(user, settings, sport_ids, limit=6) -> list:
    """
    Published official routines covering any of the player's sports. Free
    first unless they have the Pro library; then by how many of their goals
    it serves; then whether it fits their spaces; then its order.
    """
    has_pro = has_pro_library(user)
    rows = official_queryset().prefetch_related("goals")
    if sport_ids:
        rows = sport_rules.for_sports(rows, sport_ids)
    rows = list(rows)

    goal_ids = {goal.id for goal in settings.goals.all()} if settings else set()
    spaces = set(settings.spaces or []) if settings else set()

    def rank(routine):
        locked_rank = 0 if has_pro or routine.access == catalog.FREE else 1
        overlap = len(goal_ids & {goal.id for goal in routine.goals.all()})
        fits = 1 if spaces and spaces & set(routine_spaces(routine.ordered_items)) else 0
        return (locked_rank, -overlap, -fits, routine.order, routine.name)

    rows.sort(key=rank)
    return [routine_item(row, has_pro=has_pro) for row in rows[:limit]]
