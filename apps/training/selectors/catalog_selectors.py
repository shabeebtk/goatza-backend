"""GET /training/catalog and GET /training/home."""

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.streaks.services.streak_service import StreakService
from apps.training import catalog
from apps.training import sports as sport_rules
from apps.training.models import (
    TrainingCategory,
    TrainingEquipment,
    TrainingGoal,
    TrainingRoutine,
    TrainingSession,
    TrainingSettings,
)
from apps.training.selectors.common import session_exercises_prefetch, window_start
from apps.training.selectors.program_selectors import home_programs
from apps.training.selectors.routine_selectors import mine_recent, suggested
from apps.training.serializers import session_item
from apps.training.services.access import (
    account_of,
    card_designs_allowed,
    has_pro_library,
    history_days,
    player_sports,
)


def _sport_ids(row):
    return sorted(str(sport.id) for sport in row.sports.all())


def _field(key):
    spec = catalog.FIELDS[key]
    return {
        "key": key, "label": spec["label"], "unit": spec["unit"],
        "decimals": spec["decimals"],
        "min": catalog.number(spec["min"]), "max": catalog.number(spec["max"]),
    }


def measures_payload() -> list:
    return [
        {
            "key": key,
            "label": spec["label"],
            "fields": [_field(field) for field in spec["fields"]],
            "optional_fields": [_field(field) for field in spec["optional_fields"]],
            "targets": [{"key": field, "required": required} for field, required in spec["targets"]],
            "primary": spec["primary"],
            "pb_metrics": [
                {
                    "key": metric["key"], "label": metric["label"],
                    "field": metric["field"], "best": metric["best"],
                    "bucket_field": metric["bucket"],
                }
                for metric in spec["pb_metrics"]
            ],
        }
        for key, spec in catalog.MEASURES.items()
    ]


def catalog_payload(user) -> dict:
    sports = player_sports(user)
    sport_ids = [row.sport_id for row in sports]

    def rows(model):
        queryset = model.objects.filter(is_active=True).prefetch_related("sports")
        return sport_rules.for_sports(queryset, sport_ids).order_by("order", "name")

    account = account_of(user)
    designs = card_designs_allowed(user)

    return {
        "sports": [
            {
                "id": str(row.sport_id), "name": row.sport.name,
                "icon_name": row.sport.icon_name, "is_primary": row.is_primary,
            }
            for row in sports
        ],
        "categories": [
            {"key": row.key, "name": row.name, "icon": row.icon,
             "sport_ids": _sport_ids(row), "order": row.order}
            for row in rows(TrainingCategory)
        ],
        "equipment": [
            {"key": row.key, "name": row.name, "icon": row.icon, "sport_ids": _sport_ids(row)}
            for row in rows(TrainingEquipment)
        ],
        "goals": [
            {"key": row.key, "name": row.name, "sport_ids": _sport_ids(row)}
            for row in rows(TrainingGoal)
        ],
        "measures": measures_payload(),
        "levels": [{"key": key, "label": label} for key, label in catalog.LEVELS],
        "spaces": [{"key": key, "label": label} for key, label in catalog.SPACES],
        "season_phases": [{"key": key, "label": label} for key, label in catalog.SEASON_PHASES],
        "session_minutes": list(catalog.SESSION_MINUTES),
        "card_designs": [
            {"key": key, "label": label, "pro": pro} for key, label, pro in catalog.CARD_DESIGNS
        ],
        "limits": {
            "routines": {
                "limit": entitlements.limit_of(account, FeatureKey.PERSON_TRAINING_ROUTINES),
                "used": TrainingRoutine.objects.filter(owner=user).count(),
                "ceiling": catalog.ROUTINES_CEILING,
            },
            "history_days": history_days(user),
        },
        "pro": {
            "library": has_pro_library(user),
            "card_designs": len(designs) > len(catalog.FREE_CARD_DESIGNS),
        },
    }


def recent_sessions(user, limit=3) -> list:
    rows = (
        TrainingSession.objects
        .filter(user=user, is_deleted=False)
        .prefetch_related(session_exercises_prefetch())
        .order_by("-local_date", "-started_at", "-id")
    )
    start = window_start(user)
    if start is not None:
        rows = rows.filter(local_date__gte=start)
    return [session_item(row) for row in rows[:limit]]


def home_payload(user) -> dict:
    """
    GET /training/home. Never creates a settings row. ``program`` is the
    active program's summary + its current day's routine (or null);
    ``programs_suggested`` (≤ 4 ProgramItems) only when there is none.
    ``challenge`` is a ChallengeView or null (the badges selector, imported
    here: training never imports badges at module level; a failure there
    reads as null and never breaks the home).
    """
    from apps.badges.selectors.challenge_selectors import home_challenge_safely

    settings = (
        TrainingSettings.objects.filter(user=user)
        .prefetch_related("goals").first()
    )
    sport_ids = [row.sport_id for row in player_sports(user)]
    return {
        "onboarded": bool(settings and settings.onboarded_at),
        "streak": StreakService.payload(user),
        "recent": recent_sessions(user),
        "mine": mine_recent(user),
        "suggested": suggested(user, settings, sport_ids),
        **home_programs(user, settings, sport_ids),
        "challenge": home_challenge_safely(user, sport_ids),
    }
