"""
Challenge reads. They NEVER write and NEVER evaluate (completing happens on
the session saves and on join).

WHAT A PLAYER SEES: published challenges covering any of their sports (the
training "covers" rule), on their own calendar (``today_for``):

  * active   = starts_on ≤ today ≤ ends_on;
  * upcoming = starting within the next 30 days;
  * past     = ended, and only the ones they JOINED (newest first, ≤ 20).

A challenge's page is ``not_found`` when unpublished, outside their sports,
or ended and never joined; a past one they joined stays readable.

``value`` (joined only) is live: the counter over the window so far, one
query per joined challenge that has started (0 before it starts; a past
completed one reads its ``value_at_completion``). Everything else is a
constant number of queries: the participant counts are annotated, the
player's entries read in one query.
"""

import logging

from django.db.models import Count, Exists, OuterRef

from apps.badges.errors import challenge_not_found
from apps.badges.models import Challenge, ChallengeEntry
from apps.badges.serializers import challenge_view, session_challenge
from apps.badges.services.badge_service import sport_ids_of
from apps.badges.services.challenge_service import today_for, upcoming_until, windowed_value
from apps.training import sports as sport_rules

logger = logging.getLogger(__name__)

PAST_MAX = 20
ORDER = ("order", "starts_on", "id")


def visible(user, sport_ids=None):
    """Published challenges covering any of the player's sports."""
    if sport_ids is None:
        sport_ids = sport_ids_of(user)
    return sport_rules.for_sports(Challenge.objects.filter(is_published=True), sport_ids)


def _annotated(queryset):
    return (
        queryset
        .annotate(participants_total=Count("entries", distinct=True))
        .select_related("badge")
        .prefetch_related("badge__tiers")
    )


def _entries(user, challenges) -> dict:
    ids = [challenge.pk for challenge in challenges]
    if not ids:
        return {}
    return {
        entry.challenge_id: entry
        for entry in ChallengeEntry.objects.filter(user=user, challenge_id__in=ids)
    }


def _value(user, challenge, entry, today):
    if entry is None:
        return None
    if challenge.starts_on > today:
        return 0
    if challenge.ends_on < today and entry.value_at_completion is not None:
        return entry.value_at_completion
    return windowed_value(user, challenge, today)


def _view(user, challenge, entry, today) -> dict:
    return challenge_view(
        challenge, today=today, entry=entry,
        value=_value(user, challenge, entry, today),
        participants=getattr(challenge, "participants_total", 0),
    )


def challenges_payload(user) -> dict:
    """GET /badges/challenges → {active, upcoming, past}."""
    today = today_for(user)
    shown = _annotated(visible(user))
    active = list(shown.filter(starts_on__lte=today, ends_on__gte=today).order_by(*ORDER))
    upcoming = list(
        shown.filter(starts_on__gt=today, starts_on__lte=upcoming_until(today)).order_by(*ORDER)
    )
    joined = ChallengeEntry.objects.filter(user=user, challenge=OuterRef("pk"))
    past = list(
        shown.filter(ends_on__lt=today).filter(Exists(joined))
        .order_by("-ends_on", "-starts_on", "id")[:PAST_MAX]
    )
    entries = _entries(user, active + upcoming + past)
    return {
        "active": [_view(user, row, entries.get(row.id), today) for row in active],
        "upcoming": [_view(user, row, entries.get(row.id), today) for row in upcoming],
        "past": [_view(user, row, entries.get(row.id), today) for row in past],
    }


def challenge_payload(user, slug) -> dict:
    """GET /badges/challenges/<slug> → ChallengeView, or the one not_found."""
    challenge = (
        _annotated(visible(user)).filter(slug=slug).first()
        if isinstance(slug, str) and slug else None
    )
    if challenge is None:
        raise challenge_not_found()
    today = today_for(user)
    entry = ChallengeEntry.objects.filter(user=user, challenge=challenge).first()
    if entry is None and challenge.ends_on < today:
        raise challenge_not_found()
    return _view(user, challenge, entry, today)


def challenge_answer(user, challenge) -> dict:
    """The ChallengeView a join or a leave answers (read again: participants moved)."""
    row = _annotated(Challenge.objects.filter(pk=challenge.pk)).first()
    entry = ChallengeEntry.objects.filter(user=user, challenge=row).first()
    return _view(user, row, entry, today_for(user))


# ---------------------------------------------------------------------------
# the training home and the session answers
# ---------------------------------------------------------------------------

def home_challenge(user, sport_ids=None):
    """
    GET /training/home's ``challenge``: their first live joined UNCOMPLETED
    challenge, else their first live completed one, else the first live one
    they haven't joined (``joined`` false: the promo), else None.
    """
    today = today_for(user)
    live = list(
        _annotated(visible(user, sport_ids))
        .filter(starts_on__lte=today, ends_on__gte=today).order_by(*ORDER)
    )
    if not live:
        return None
    entries = _entries(user, live)
    open_joined = [row for row in live if row.id in entries and entries[row.id].completed_at is None]
    completed = [row for row in live if row.id in entries and entries[row.id].completed_at is not None]
    promo = [row for row in live if row.id not in entries]
    for group in (open_joined, completed, promo):
        if group:
            return _view(user, group[0], entries.get(group[0].id), today)
    return None


def home_challenge_safely(user, sport_ids=None):
    """:func:`home_challenge`, but a failure is logged and reads as None: never breaks the home."""
    try:
        return home_challenge(user, sport_ids)
    except Exception:
        logger.exception("challenges: the home card failed for user %s", getattr(user, "id", None))
        return None


def session_challenges(user, results=()) -> list:
    """
    A session answer's ``challenges``: their joined challenges live today
    (shown ones only), AFTER the save. ``results`` are this save's
    evaluation (``ChallengeService.evaluate``): their values are reused and
    ``completed_now`` comes from them alone.
    """
    today = today_for(user)
    known = {result["challenge"].id: result for result in results}
    live_ids = visible(user).filter(starts_on__lte=today, ends_on__gte=today).values("pk")
    entries = (
        ChallengeEntry.objects.filter(user=user, challenge__in=live_ids)
        .select_related("challenge")
        .order_by("challenge__order", "challenge__starts_on", "challenge__id")
    )
    rows = []
    for entry in entries:
        challenge = entry.challenge
        result = known.get(challenge.id)
        value = result["value"] if result is not None else windowed_value(user, challenge, today)
        rows.append(session_challenge(
            challenge, entry=entry, value=value,
            completed_now=bool(result and result["completed_now"]),
        ))
    return rows


def session_challenges_safely(user, results=()) -> list:
    """:func:`session_challenges`, but a failure is logged and answers []: never breaks the save."""
    try:
        return session_challenges(user, results)
    except Exception:
        logger.exception(
            "challenges: the session answer failed for user %s", getattr(user, "id", None)
        )
        return []
