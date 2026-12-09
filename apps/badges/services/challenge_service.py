"""
ChallengeService: the ONLY writer of ``ChallengeEntry``, and the maker of a
challenge's reward badge (``sync_badge``).

WHAT A CHALLENGE IS. Goatza's goal with dates: a windowable counter, a
target, and a window of the player's LOCAL dates (``local_date``), both ends
inclusive. Players JOIN; everyone who reaches the target inside the window
completes it and earns its badge. Nobody is ranked anywhere.

THE RULES.
  * ``join``: a player (``lock_user``), a published challenge covering their
    sports (``sports.covers``) that isn't over (``ends_on`` ≥ their today).
    An upcoming one may be joined early. Idempotent. Anything else is the
    one ``not_found``. Joining evaluates that challenge at once: a player
    already past the target completes it (and earns the badge) right there.
  * ``leave``: deletes an UNCOMPLETED entry; a completed one is ``invalid``
    ("You've completed this challenge."), and there is no way out of it.
  * ``evaluate``: their joined, uncompleted, PUBLISHED challenges whose
    window has started (``starts_on`` ≤ their today), still open or already
    over (a session logged late for the last day still counts, inside the
    window). The value is the counter over ``starts_on`` .. min(``ends_on``,
    today); reaching the target stamps ``completed_at`` and
    ``value_at_completion``. In ONE transaction under the player's lock (the
    badges pattern). When anything completed, the reward badge is earned in
    the same request (``BadgeService.evaluate_safely`` on
    ``challenge_completed``), and its ``new_badges`` come back with the results.
  * NEVER UN-COMPLETED. A completed entry is kept for good: deleting the
    sessions that completed it changes nothing (the badges rule: progress
    isn't taken away, and the data is self-reported either way).
  * An UNPUBLISHED challenge is frozen: it is not joined, evaluated or shown.
    Published again, it picks up from the sessions themselves (values are
    counted, never accumulated).

``evaluate_safely`` is what the session hooks call: a challenge bug must
never break the save that triggered it.
"""

import datetime
import logging

from django.db import transaction
from django.utils import timezone

from apps.badges import counters as counter_registry
from apps.badges.counters import CHALLENGE_COMPLETED
from apps.badges.errors import CHALLENGE_COMPLETED_MESSAGE, challenge_not_found, invalid
from apps.badges.models import GOLD, Badge, BadgeTier, Challenge, ChallengeEntry
from apps.badges.services.badge_service import BadgeService, is_eligible, sport_ids_of
from apps.streaks.services.streak_service import StreakService
from apps.training import sports as sport_rules
from apps.training.errors import TrainingError
from apps.training.services.access import lock_user

logger = logging.getLogger(__name__)

# "Upcoming" on the list and on /badges/me: starting within this many days.
UPCOMING_DAYS = 30
REWARD_UNIT = "challenge"


def today_for(user):
    """The player's local date (``StreakService.today_for``): every challenge date is theirs."""
    return StreakService.today_for(user)


def upcoming_until(today):
    return today + datetime.timedelta(days=UPCOMING_DAYS)


def is_live(challenge, today) -> bool:
    return challenge.starts_on <= today <= challenge.ends_on


def windowed_value(user, challenge, today) -> int:
    """The challenge's counter over its window so far: ``starts_on`` .. min(``ends_on``, today)."""
    return counter_registry.value(
        user, challenge.counter, challenge.param,
        challenge.starts_on, min(challenge.ends_on, today),
    )


def merge_new_badges(*lists) -> list:
    """The lists' badges in order, once per key (the first one wins)."""
    seen, merged = set(), []
    for entries in lists:
        for entry in entries or ():
            if entry.get("key") in seen:
                continue
            seen.add(entry.get("key"))
            merged.append(entry)
    return merged


def _visible_challenge(user, slug):
    """A published challenge covering the player's sports, or the one ``not_found``."""
    challenge = (
        Challenge.objects.filter(slug=slug, is_published=True)
        .prefetch_related("sports").first()
        if isinstance(slug, str) and slug else None
    )
    if challenge is None or not sport_rules.covers(challenge, sport_ids_of(user)):
        raise challenge_not_found()
    return challenge


class ChallengeService:

    # ------------------------------------------------------------------
    # the reward badge
    # ------------------------------------------------------------------

    @staticmethod
    def sync_badge(challenge) -> Badge:
        """
        Make the challenge's reward badge when it is missing, and keep it in
        step on every save (the admin's ``save_related``, the seed): key
        ``challenge_<slug>``, the challenge's name, icon, sports and order,
        "Completed {name}", counter ``challenge_completed`` with the slug as
        its param, active, ONE gold tier at 1, unit "challenge". It is earned
        through the normal badge evaluation, so the badges page, the
        profile, the seen flow and the "Badge earned" notification all work
        unchanged. Call it after the challenge's sports are saved.
        """
        name = (challenge.name or "").strip()
        values = {
            "name": name,
            "description": f"Completed {name}",
            "icon": challenge.icon,
            "unit": REWARD_UNIT,
            "unit_singular": REWARD_UNIT,
            "counter": CHALLENGE_COMPLETED,
            "param": challenge.slug,
            "order": challenge.order,
            "is_active": True,
        }
        wanted_sports = set(challenge.sports.values_list("id", flat=True))

        with transaction.atomic():
            badge = (
                Badge.objects.filter(pk=challenge.badge_id).first() if challenge.badge_id
                else Badge.objects.filter(key=challenge.badge_key).first()
            )
            if badge is None:
                badge = Badge(key=challenge.badge_key, **values)
                badge.save()
            elif any(getattr(badge, field) != value for field, value in values.items()):
                for field, value in values.items():
                    setattr(badge, field, value)
                badge.save()

            if set(badge.sports.values_list("id", flat=True)) != wanted_sports:
                badge.sports.set(wanted_sports)
            if dict(badge.tiers.values_list("tier", "threshold")) != {GOLD: 1}:
                # A UserBadge stores the tier's NAME: nothing earned points at these rows.
                badge.tiers.all().delete()
                BadgeTier.objects.create(badge=badge, tier=GOLD, threshold=1)

            if challenge.badge_id != badge.id:
                Challenge.objects.filter(pk=challenge.pk).update(badge=badge)
                challenge.badge = badge
        return badge

    # ------------------------------------------------------------------
    # join and leave
    # ------------------------------------------------------------------

    @staticmethod
    def join(user, slug):
        """
        POST /badges/challenges/<slug>/join → ``(challenge, new_badges)``.
        Published, covering their sports, not over (an upcoming one joins
        early); twice is the same entry. Evaluated at once, so a player
        already past the target completes it here.
        """
        today = today_for(user)
        with transaction.atomic():
            locked = lock_user(user)
            challenge = _visible_challenge(locked, slug)
            if challenge.ends_on < today:
                raise challenge_not_found()
            ChallengeEntry.objects.get_or_create(
                user=locked, challenge=challenge, defaults={"joined_at": timezone.now()}
            )
        _, new_badges = ChallengeService.evaluate_safely(locked, only=[challenge])
        return challenge, new_badges

    @staticmethod
    def leave(user, slug):
        """
        POST /badges/challenges/<slug>/leave → the challenge. Deletes an
        uncompleted entry; a completed one can't be left (``invalid``); no
        entry is ``not_found``. Their sessions still count if they join again
        before it ends (values are counted from the sessions, never kept).
        """
        with transaction.atomic():
            locked = lock_user(user)
            entry = (
                ChallengeEntry.objects.select_related("challenge")
                .filter(user=locked, challenge__slug=slug).first()
                if isinstance(slug, str) and slug else None
            )
            if entry is None:
                raise challenge_not_found()
            if entry.completed_at is not None:
                raise invalid(CHALLENGE_COMPLETED_MESSAGE)
            challenge = entry.challenge
            entry.delete()
        return challenge

    # ------------------------------------------------------------------
    # evaluation
    # ------------------------------------------------------------------

    @staticmethod
    def evaluate(user, *, only=None):
        """
        Complete what ``user`` has reached (see the module docstring) →
        ``(results, new_badges)``: ``results`` = ``[{challenge, value,
        completed_now}]`` for every entry looked at; ``new_badges`` = the
        reward badges this earned. ``only``: just these challenges.
        """
        if not is_eligible(user):
            return [], []
        today = today_for(user)
        results = []
        with transaction.atomic():
            try:
                locked = lock_user(user)
            except TrainingError:
                return [], []  # no longer a player (the role changed under us)
            if not is_eligible(locked):
                return [], []

            entries = (
                ChallengeEntry.objects
                .filter(
                    user=locked, completed_at__isnull=True,
                    challenge__is_published=True, challenge__starts_on__lte=today,
                )
                .select_related("challenge")
                .order_by("challenge__order", "challenge__starts_on")
            )
            if only is not None:
                entries = entries.filter(challenge__in=[challenge.pk for challenge in only])

            now = timezone.now()
            for entry in entries:
                challenge = entry.challenge
                value = windowed_value(locked, challenge, today)
                completed_now = value >= challenge.target
                if completed_now:
                    entry.completed_at = now
                    entry.value_at_completion = value
                    entry.save(update_fields=["completed_at", "value_at_completion"])
                results.append(
                    {"challenge": challenge, "value": value, "completed_now": completed_now}
                )

        new_badges = []
        if any(result["completed_now"] for result in results):
            new_badges = BadgeService.evaluate_safely(user, counters=[CHALLENGE_COMPLETED])
        return results, new_badges

    @staticmethod
    def evaluate_safely(user, **kwargs):
        """
        :meth:`evaluate`, but NEVER raises: any failure is logged with the user
        id and answers ``([], [])``. A challenge bug must never break the
        session save that triggered it (the next save evaluates again).
        """
        try:
            return ChallengeService.evaluate(user, **kwargs)
        except Exception:
            logger.exception(
                "challenges: evaluation failed for user %s", getattr(user, "id", None)
            )
            return [], []
