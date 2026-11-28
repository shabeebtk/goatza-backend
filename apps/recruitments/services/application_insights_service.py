"""
Application insights (Pro, ``person.application_insights``): what the
applicant may know about their own application.

  * ``applicants_count`` — applications on the trial that are not withdrawn.
    Free sees it too: it is no more than the club's own "N applied".
  * ``seen_by_club_at`` — when the club first opened or acted on it
    (``first_viewed_at``, application_seen_service).
  * ``applied_rank`` — "You were applicant #12": one more than the
    applications not withdrawn that came in before this one.
  * ``match`` — how they fit the trial, computed NOW from their profile today
    (``PlayerContextSelector.resolve`` + ``MatchScoreService.score``), not as
    they were when they applied. The chips, never the score.

PRO NEVER CHANGES THE CLUB'S SIDE: nothing here is written, and the club's
applicant list never reads any of it (CLAUDE.md, Plans rule 6).

QUERIES (warm entitlement cache): locked, 1 (the application, its counts as
subqueries). Unlocked, about 10: the application, the player context (their
profile, two follow reads, sports, positions), the trial with its positions
and age groups (and the distance, as an annotation), and the names of their
positions in the trial's sport.
"""

from django.db.models import (
    Count,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.recruitments.models import (
    Recruitment,
    RecruitmentApplication,
    RecruitmentPosition,
)
from apps.recruitments.selectors.player_context_selectors import (
    PlayerContextSelector,
)
from apps.recruitments.selectors.recruitment_selectors import RecruitmentSelector
from apps.recruitments.services.eligibility_service import birth_year_in_category
from apps.recruitments.services.match_score_service import MatchScoreService
from apps.sports.models import SportPosition

WITHDRAWN = RecruitmentApplication.Status.WITHDRAWN


def _count(queryset):
    """A COUNT of ``queryset`` as a subquery, 0 when it is empty."""
    return Coalesce(
        Subquery(
            queryset.order_by()
            .values("recruitment_id")
            .annotate(n=Count("id"))
            .values("n")[:1],
            output_field=IntegerField(),
        ),
        Value(0),
    )


def get_own_application(user, application_id):
    """
    The applicant's own application with its two counts, or None: someone
    else's, a missing one and one on a deleted trial are all the same None
    (the caller's 404).
    """
    live = RecruitmentApplication.objects.filter(
        recruitment_id=OuterRef("recruitment_id")
    ).exclude(status=WITHDRAWN)

    application = (
        RecruitmentApplication.objects
        .filter(id=application_id, applicant=user)
        .select_related("recruitment")
        .annotate(
            applicants_count=_count(live),
            # Earlier = applied before it, or at the same instant with a
            # smaller id (UUIDv7 sorts by time), so every rank is distinct.
            applied_before=_count(
                live.filter(
                    Q(applied_at__lt=OuterRef("applied_at"))
                    | Q(applied_at=OuterRef("applied_at"), id__lt=OuterRef("id"))
                )
            ),
        )
        .first()
    )
    if application is None or application.recruitment.is_deleted:
        return None
    return application


def application_insights(actor, application, now=None) -> dict:
    """The insights payload for the applicant's own ``application`` (from
    ``get_own_application``). Locked never refuses: it answers the count and
    nulls."""
    user = actor.user
    unlocked = entitlements.is_enabled(
        entitlements.account_for_user(user),
        FeatureKey.PERSON_APPLICATION_INSIGHTS,
    )
    if not unlocked:
        return {
            "locked": True,
            "applicants_count": application.applicants_count,
            "seen_by_club_at": None,
            "applied_rank": None,
            "match": None,
        }

    return {
        "locked": False,
        "applicants_count": application.applicants_count,
        "seen_by_club_at": application.first_viewed_at,
        "applied_rank": application.applied_before + 1,
        "match": _match(actor, application.recruitment_id, now or timezone.now()),
    }


def _match(actor, recruitment_id, now):
    context = PlayerContextSelector.resolve(actor)

    # Loaded the way MatchScoreService.score asks: positions and age groups
    # prefetched, and ``distance_km`` annotated when the player is locatable.
    queryset = (
        Recruitment.objects
        .filter(pk=recruitment_id)
        .select_related("organization")
        .prefetch_related(
            Prefetch(
                "positions",
                queryset=RecruitmentPosition.objects.select_related("position"),
            ),
            "age_categories",
        )
    )
    if context.center is not None:
        queryset = RecruitmentSelector.annotate_distance(
            queryset, context.center, now=now
        )
    recruitment = queryset.first()

    result = MatchScoreService.score(recruitment, context, now)

    wanted = sorted(
        recruitment.positions.all(),
        key=lambda row: (not row.is_primary, row.position.name.lower()),
    )
    your_positions = []
    if context.position_ids:
        # The ones in this trial's sport: the only ones that can overlap.
        your_positions = list(
            SportPosition.objects
            .filter(id__in=context.position_ids, sport_id=recruitment.sport_id)
            .order_by("name")
            .values_list("name", flat=True)
        )

    age_eligible, age_category = _age(recruitment, context.birth_year)

    return {
        "sport_match": result.sport_match,
        "position_match": result.position_match,
        "your_positions": your_positions,
        "wanted_positions": [row.position.name for row in wanted],
        "distance_km": (
            int(round(result.distance_km))
            if result.distance_km is not None else None
        ),
        "is_remote": recruitment.is_remote,
        "age_eligible": age_eligible,
        "age_category": age_category,
        "based_on": "profile_today",
    }


def _age(recruitment, birth_year):
    """
    ``(age_eligible, age_category)``: whether their birth year fits one of
    the trial's age groups today, and the first group (in display order) it
    fits. Unknown birth year → (None, None). No groups means open to every
    age → (True, None). The same band reading as the eligibility badge.
    """
    if birth_year is None:
        return None, None
    categories = list(recruitment.age_categories.all())
    if not categories:
        return True, None
    for category in categories:
        if birth_year_in_category(category, birth_year):
            return True, (category.title or "").strip() or None
    return False, None
