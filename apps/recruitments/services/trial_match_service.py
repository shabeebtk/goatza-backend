# recruitments/services/trial_match_service.py
"""
Which players a trial suits: THE matching, for trial alerts now and for
boosting a trial to nearby players in Phase 4. Nothing alert-specific lives
here beyond the options ``find`` takes: what to DO with the matches (push,
digest, boost) is the caller's.

THE RULE CHAIN, in order (``find``):

  1. THE TRIAL MUST BE ACCEPTING (``refusal_reason``), otherwise []: active,
     not deleted, its club not suspended, the deadline (when it has one) in
     the future, the trial not over (trial_window), applications still open
     (``applications_close_at``) and under ``max_applications``, and
     visibility public or followers-only. Private → [].
  2. CANDIDATES, in SQL: active players (role=player) not locked by the
     guardian gate (its BLOCKING_STATUSES, never re-derived), who play the
     trial's sport, are not active members of the posting club, are not
     blocked either way with it, and have not applied to this trial. A
     followers-only trial takes only the club's followers. With
     ``respect_alert_settings``, only players whose alerts are on (no
     settings row = on). Unless the trial is remote, the profile must have
     coordinates inside a box of MAX_TRIAL_ALERT_RADIUS_KM (100) around the
     trial (``radius_km_override`` when given).
  3. IN PYTHON, over (id, lat, lng, radius) rows: the haversine distance to
     the trial, kept when within the player's radius (no row → the default,
     or ``radius_km_override`` for everyone). Remote trials skip this and
     carry distance None. Sorted nearest first; past ``limit`` a WARNING
     names both counts and the nearest ``limit`` are kept.
  4. ``PlayerContextSelector.build_many`` for the survivors, then
     ``MatchScoreService.score`` each against the trial (prefetched ONCE).
     Kept when ``is_eligible`` (the same verdict Discover's factual rails
     use: age, gender, deadline), the sport matches, and the positions do
     not rule them out: dropped ONLY when the trial lists positions AND the
     player lists positions in the trial's sport AND none overlap.
  5. ``reasons``: {sport, positions (matched names), distance_km (int, None
     when remote), is_remote, age_category (matched group title or None)}.

WHERE THE TRIAL IS. The same answer Discover's distance gives: the live
trial centres with coordinates, or the trial's own pin when it has none
(``RecruitmentSelector.annotate_distance``). A non-remote trial with neither
matches nobody: there is no "near" to measure.

BOUNDED QUERIES: at most ten, whatever the candidate count: the trial and its
two prefetches, its centres, the candidates, build_many's four, and the
sport's positions.
"""

import logging
from dataclasses import dataclass

from django.db.models import Prefetch, Q
from django.utils import timezone

from apps.accounts.models import User
from apps.connections.models import Follow
from apps.guardians.permissions import BLOCKING_STATUSES
from apps.moderation.models import Block
from apps.organization.models import OrganizationMember
from apps.recruitments.distances import (
    DEFAULT_MAX_DISTANCE_KM,
    MAX_TRIAL_ALERT_RADIUS_KM,
)
from apps.recruitments.models import (
    Recruitment,
    RecruitmentApplication,
    RecruitmentPosition,
    TrialSession,
)
from apps.recruitments.selectors.player_context_selectors import (
    PlayerContextSelector,
)
from apps.recruitments.services.eligibility_service import (
    birth_year_in_category,
)
from apps.recruitments.services.match_score_service import (
    SPORT_NONE,
    MatchResult,
    MatchScoreService,
)
from apps.recruitments.trial_window import is_trial_over, live_session_q
from apps.sports.models import SportPosition
from services.geo import haversine

logger = logging.getLogger(__name__)

# The most players one call returns. Past it the nearest are kept and a
# WARNING says so: a trial matching more than this is a sign to batch, not
# something to truncate silently.
MAX_ALERT_CANDIDATES = 5000

# Why a trial is not accepting (``refusal_reason``), for logs and tests.
REFUSED_DELETED = "deleted"
REFUSED_NOT_ACTIVE = "not_active"
REFUSED_CLUB_SUSPENDED = "club_suspended"
REFUSED_DEADLINE = "deadline_passed"
REFUSED_TRIAL_OVER = "trial_over"
REFUSED_APPLICATIONS_CLOSED = "applications_closed"
REFUSED_FULL = "full"
REFUSED_PRIVATE = "private"

OPEN_VISIBILITIES = (
    Recruitment.Visibility.PUBLIC,
    Recruitment.Visibility.FOLLOWERS_ONLY,
)


def positions_rule_out(trial_position_ids, player_position_ids, sport_position_ids):
    """
    Rule 4's positions half, the one spelling of it: a player is ruled out
    ONLY when the trial lists positions AND the player lists positions in the
    trial's sport AND none overlap. Shared with the boosts delivery, which
    asks the same question of one viewer.
    """
    if not trial_position_ids:
        return False
    theirs = set(player_position_ids) & set(sport_position_ids)
    return bool(theirs) and not theirs & set(trial_position_ids)


def fits(match, context, trial_position_ids, sport_position_ids):
    """Rule 4 for one scored player: eligible, the sport, the positions."""
    if not match.is_eligible or match.sport_match == SPORT_NONE:
        return False
    return not positions_rule_out(
        trial_position_ids, context.position_ids, sport_position_ids
    )


@dataclass(frozen=True)
class TrialMatch:
    """One player the trial suits, and why."""

    user_id: object
    match: MatchResult
    distance_km: float | None
    reasons: dict


def refusal_reason(recruitment, now):
    """
    Why ``recruitment`` is not taking applications from new players right
    now, or None when it is. Rule 1 of the chain; the digest asks it again
    before it sends. Reads ``recruitment.organization``.

    A trial with NO deadline is open (the same reading as Discover and
    ``is_accepting_applications``): the deadline is optional.
    """
    if recruitment.is_deleted:
        return REFUSED_DELETED
    if recruitment.status != Recruitment.Status.ACTIVE:
        return REFUSED_NOT_ACTIVE
    if recruitment.organization.is_suspended:
        return REFUSED_CLUB_SUSPENDED

    deadline = recruitment.application_deadline
    if deadline is not None and deadline <= now:
        return REFUSED_DEADLINE
    if is_trial_over(recruitment.trial_end_date, now):
        return REFUSED_TRIAL_OVER

    # The apply gate's own window: on an "attend every date" trial it shuts
    # on the first session, before the deadline.
    closes_at = recruitment.applications_close_at
    if closes_at is not None and closes_at <= now:
        return REFUSED_APPLICATIONS_CLOSED
    if (
        recruitment.max_applications is not None
        and recruitment.applications_count >= recruitment.max_applications
    ):
        return REFUSED_FULL

    if recruitment.visibility not in OPEN_VISIBILITIES:
        return REFUSED_PRIVATE
    return None


class TrialMatchService:

    @classmethod
    def find(
        cls,
        recruitment,
        now=None,
        *,
        respect_alert_settings=True,
        radius_km_override=None,
        limit=MAX_ALERT_CANDIDATES,
    ):
        """
        ``[TrialMatch, ...]`` nearest first (module docstring for the
        rules). ``recruitment`` may be any instance of the row: it is reloaded
        here with what the scorer needs, so a caller never has to know.
        """
        now = now or timezone.now()

        recruitment = cls._load(recruitment.pk)
        if recruitment is None:
            return []

        reason = refusal_reason(recruitment, now)
        if reason is not None:
            logger.info(
                f"TrialMatchService | not accepting | "
                f"recruitment={recruitment.id} reason={reason}"
            )
            return []

        points = None
        if not recruitment.is_remote:
            points = cls._trial_points(recruitment, now)
            if not points:
                logger.info(
                    f"TrialMatchService | no location | "
                    f"recruitment={recruitment.id}"
                )
                return []

        box_km = (
            radius_km_override
            if radius_km_override is not None
            else MAX_TRIAL_ALERT_RADIUS_KM
        )
        rows = cls._candidates(
            recruitment, points, box_km, respect_alert_settings
        ).values_list(
            "id",
            "profile__latitude",
            "profile__longitude",
            "trial_alert_settings__radius_km",
        )

        nearby = cls._within_radius(rows, points, radius_km_override)
        if len(nearby) > limit:
            logger.warning(
                f"TrialMatchService | candidate limit hit | "
                f"recruitment={recruitment.id} matched={len(nearby)} "
                f"kept={limit}"
            )
            nearby = nearby[:limit]
        if not nearby:
            return []

        return cls._score(recruitment, nearby, now)

    # ------------------------------------------------------------ #
    # STEPS
    # ------------------------------------------------------------ #

    @staticmethod
    def _load(recruitment_id):
        """The trial with everything ``MatchScoreService.score`` reads:
        positions (with their SportPosition) and age groups prefetched, the
        club for the verified nudge, the sport for the reasons."""
        return (
            Recruitment.objects
            .filter(pk=recruitment_id)
            .select_related("organization", "sport")
            .prefetch_related(
                Prefetch(
                    "positions",
                    queryset=RecruitmentPosition.objects.select_related(
                        "position"
                    ),
                ),
                "age_categories",
            )
            .first()
        )

    @classmethod
    def trial_points(cls, recruitment, now=None):
        """
        Where the trial is, as ``[(lat, lng), ...]`` ([] when nowhere): the
        public name of the rule below, for boosts (a boosted trial's audience
        is measured from exactly the places its alerts are).
        """
        return cls._trial_points(recruitment, now or timezone.now())

    @staticmethod
    def _trial_points(recruitment, now):
        """Where the trial is: its live centres with coordinates, else its
        own pin, else nowhere ([])."""
        centres = list(
            TrialSession.objects
            .filter(
                live_session_q(now),
                recruitment=recruitment,
                latitude__isnull=False,
                longitude__isnull=False,
            )
            .values_list("latitude", "longitude")
        )
        if centres:
            return centres
        if recruitment.latitude is not None and recruitment.longitude is not None:
            return [(recruitment.latitude, recruitment.longitude)]
        return []

    @staticmethod
    def _candidates(recruitment, points, box_km, respect_alert_settings):
        """Rule 2, as one query. Every exclusion is a subquery on a
        non-null column: a NULL inside NOT IN would empty the whole set."""
        org_id = recruitment.organization_id

        queryset = (
            User.objects
            .filter(
                is_active=True,
                role=User.Role.PLAYER,
                sports__sport_id=recruitment.sport_id,
            )
            .exclude(guardian_consent_status__in=BLOCKING_STATUSES)
            .exclude(
                id__in=OrganizationMember.objects.filter(
                    organization_id=org_id,
                    status=OrganizationMember.Status.ACTIVE,
                ).values("user_id")
            )
            .exclude(
                id__in=Block.objects.filter(
                    blocker_org_id=org_id, blocked_user__isnull=False
                ).values("blocked_user_id")
            )
            .exclude(
                id__in=Block.objects.filter(
                    blocked_org_id=org_id, blocker_user__isnull=False
                ).values("blocker_user_id")
            )
            .exclude(
                id__in=RecruitmentApplication.objects.filter(
                    recruitment_id=recruitment.id
                ).values("applicant_id")
            )
        )

        if recruitment.visibility == Recruitment.Visibility.FOLLOWERS_ONLY:
            queryset = queryset.filter(
                id__in=Follow.objects.filter(
                    following_org_id=org_id, follower_user__isnull=False
                ).values("follower_user_id")
            )

        if respect_alert_settings:
            queryset = queryset.filter(
                Q(trial_alert_settings__isnull=True)
                | Q(trial_alert_settings__enabled=True)
            )

        if points is not None:
            in_a_box = Q()
            for latitude, longitude in points:
                box = haversine.bounding_box(latitude, longitude, box_km)
                in_a_box |= Q(
                    profile__latitude__gte=box["min_lat"],
                    profile__latitude__lte=box["max_lat"],
                    profile__longitude__gte=box["min_lng"],
                    profile__longitude__lte=box["max_lng"],
                )
            queryset = queryset.filter(
                in_a_box,
                profile__latitude__isnull=False,
                profile__longitude__isnull=False,
            )

        return queryset.order_by("id")

    @staticmethod
    def _within_radius(rows, points, radius_km_override):
        """Rule 3: [(user_id, distance_km | None), ...] nearest first."""
        nearby = []
        for user_id, latitude, longitude, radius_km in rows:
            if points is None:
                nearby.append((user_id, None))
                continue

            distance = min(
                haversine.distance_between(
                    latitude, longitude, point_lat, point_lng
                )
                for point_lat, point_lng in points
            )
            allowed = (
                radius_km_override
                if radius_km_override is not None
                else (radius_km or DEFAULT_MAX_DISTANCE_KM)
            )
            if distance <= allowed:
                nearby.append((user_id, distance))

        # Rows arrive ordered by id, and sort() is stable, so equal distances
        # (and every remote row) keep a fixed order.
        nearby.sort(key=lambda pair: pair[1] if pair[1] is not None else 0.0)
        return nearby

    @classmethod
    def _score(cls, recruitment, nearby, now):
        """Rules 4 and 5."""
        contexts = PlayerContextSelector.build_many(
            [user_id for user_id, _ in nearby]
        )

        trial_position_ids = {
            row.position_id for row in recruitment.positions.all()
        }
        sport_position_ids = set()
        if trial_position_ids:
            sport_position_ids = set(
                SportPosition.objects
                .filter(sport_id=recruitment.sport_id)
                .values_list("id", flat=True)
            )

        matches = []
        for user_id, distance in nearby:
            context = contexts.get(user_id)
            if context is None:
                continue

            # The scorer reads distance off the row, the way Discover's SQL
            # annotation hands it over. This is our own reloaded instance,
            # so setting it per player touches nothing the caller holds.
            recruitment.distance_km = distance
            match = MatchScoreService.score(recruitment, context, now)

            if not fits(match, context, trial_position_ids, sport_position_ids):
                continue

            matches.append(TrialMatch(
                user_id=user_id,
                match=match,
                distance_km=distance,
                reasons={
                    "sport": recruitment.sport.name,
                    "positions": list(match.matched_positions),
                    "distance_km": (
                        int(round(distance)) if distance is not None else None
                    ),
                    "is_remote": recruitment.is_remote,
                    "age_category": cls._age_category(
                        recruitment, context.birth_year
                    ),
                },
            ))
        return matches

    @staticmethod
    def _age_category(recruitment, birth_year):
        """The first age group (display order) the birth year fits, by the
        same band reading as the eligibility badge; None when unknown or the
        trial has no groups."""
        if birth_year is None:
            return None
        for category in recruitment.age_categories.all():
            if birth_year_in_category(category, birth_year):
                return (category.title or "").strip() or None
        return None
