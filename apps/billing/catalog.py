"""
The catalog the plans start from: which features exist, which plans, and the
value each plan starts with for each feature.

THIS FILE IS THE STARTING POINT, NOT THE TRUTH. Once seeded, every value is a
row the founder edits in the Django admin and ``seed_catalog`` never overwrites
it (unless it is asked to with ``reset=True``). Code only ever knows feature
KEYS — ``FeatureKey`` — and asks ``apps.billing.entitlements`` about them.

Two things are still read from here at run time, both for rule 3 ("missing
data never blocks anyone"): the default of a feature whose row is missing, and
the name of the default plan when that row is missing.

Plain data and no app-model imports, so a data migration can call
``seed_catalog`` with its historical models.
"""

from django.db import models
from django.utils import timezone

PERSON = "person"
ORGANIZATION = "organization"

SWITCH = "switch"
LIMIT = "limit"

FREE = "free"
PRO = "pro"

# A plan's kind (``Plan.kind``). A MEMBERSHIP plan is what entitlements read:
# Free, Player Pro, Club Pro. A CREDITS plan is autopay for boost credits
# (Phase 4A, apps/credits): a Razorpay subscription like Pro, that never gives
# a plan, a feature or the badge.
MEMBERSHIP = "membership"
CREDITS = "credits"


class FeatureKey(models.TextChoices):
    PERSON_HIGHLIGHTS = "person.highlights", "Highlight videos"
    PERSON_CV_DESIGNS = "person.cv_designs", "CV designs"
    PERSON_MATCH_STATS = "person.match_stats", "Advanced match stats"
    PERSON_MATCH_PHOTOS = "person.match_photos", "Match photos"
    PERSON_MATCH_VIDEO_LINK = "person.match_video_link", "Match video link"
    PERSON_MATCH_GOAL_DETAILS = "person.match_goal_details", "Goal details"
    PERSON_MATCH_CARD_DESIGNS = (
        "person.match_card_designs", "Match share card designs"
    )
    PERSON_PLAYER_CARD_DESIGNS = (
        "person.player_card_designs", "Player card designs"
    )
    PERSON_MATCH_REPORT = "person.match_report", "Season report & export"
    PERSON_TRAINING_ROUTINES = (
        "person.training_routines", "Custom training routines"
    )
    PERSON_TRAINING_HISTORY_DAYS = (
        "person.training_history_days", "Training history"
    )
    PERSON_TRAINING_PRO_LIBRARY = (
        "person.training_pro_library", "Pro drills, routines & programs"
    )
    PERSON_TRAINING_CARD_DESIGNS = (
        "person.training_card_designs", "Training share card designs"
    )
    PERSON_PROFILE_VIEWERS = "person.profile_viewers", "Who viewed your profile"
    PERSON_INSTANT_TRIAL_ALERTS = (
        "person.instant_trial_alerts", "Instant trial alerts"
    )
    PERSON_APPLICATION_INSIGHTS = (
        "person.application_insights", "Application insights"
    )
    PERSON_SCOUT_TOOLS = "person.scout_tools", "Scout tools (coaches & scouts)"
    PERSON_WATCHLIST_PLAYERS = (
        "person.watchlist_players", "Watchlist players (coaches & scouts)"
    )
    PERSON_MONTHLY_CREDITS = "person.monthly_credits", "Boost credits (people)"
    PERSON_PRO_BADGE = "person.pro_badge", "Pro badge (people)"

    ORG_ACTIVE_TRIALS = "org.active_trials", "Active trials"
    ORG_SQUADS = "org.squads", "Squads"
    ORG_MEMBERS = "org.members", "Team members"
    ORG_BRANCHES = "org.branches", "Branches"
    ORG_PROGRAMS = "org.programs", "Programs on your page"
    ORG_FACILITY_PHOTOS = "org.facility_photos", "Photos per branch"
    ORG_FEATURED_PLAYERS = "org.featured_players", "Featured players"
    ORG_APPLICANT_EXPORT = "org.applicant_export", "Applicant download"
    ORG_BULK_MESSAGES = (
        "org.bulk_messages", "Message many applicants at once"
    )
    ORG_ENQUIRY_TOOLS = "org.enquiry_tools", "Enquiry export + reminders"
    ORG_ANALYTICS_DAYS = "org.analytics_days", "Analytics history"
    ORG_MONTHLY_CREDITS = "org.monthly_credits", "Boost credits (organizations)"
    ORG_PRO_BADGE = "org.pro_badge", "Pro badge (organizations)"


K = FeatureKey


def _switch(key, name, *, default, free, pro, message="", available=True,
            free_display="", pro_display=""):
    return {
        "key": key.value, "kind": SWITCH, "name": name,
        "unit": "", "unit_singular": "", "limit_message": message,
        "is_available": available,
        "default_enabled": default, "default_limit": None,
        # The value per tier: (enabled, limit, pricing text).
        "values": {
            FREE: (free, None, free_display),
            PRO: (pro, None, pro_display),
        },
    }


def _limit(key, name, unit, unit_singular, *, default, free, pro, message="",
           available=True, free_display="", pro_display=""):
    return {
        "key": key.value, "kind": LIMIT, "name": name,
        "unit": unit, "unit_singular": unit_singular, "limit_message": message,
        "is_available": available,
        "default_enabled": False, "default_limit": default,
        # The value per tier: (enabled, limit, pricing text).
        "values": {
            FREE: (False, free, free_display),
            PRO: (False, pro, pro_display),
        },
    }


# In pricing order. `default` is TODAY's behaviour and what every account gets
# while plans are off; None is no limit.
FEATURES = {
    PERSON: (
        _limit(
            K.PERSON_HIGHLIGHTS, "Highlight videos", "highlights", "highlight",
            default=10, free=10, pro=30,
            message="Your plan includes {count}. Delete one to add another.",
        ),
        # "Save as PDF" is free for everyone and never gated; Pro is the two
        # extra designs and hiding "Made with Goatza". Free still has a CV,
        # so its pricing cell names the design it gets instead of a dash.
        _switch(
            K.PERSON_CV_DESIGNS, "CV designs",
            default=False, free=False, pro=True,
            free_display="Classic", pro_display="3 designs",
        ),
        # The Match diary. Every default is OPEN, advanced stats included
        # (they were Pro-only-and-off until billing 0013): while plans are off
        # nothing in the diary is gated.
        _switch(
            K.PERSON_MATCH_STATS, "Advanced match stats",
            default=True, free=False, pro=True,
        ),
        _limit(
            K.PERSON_MATCH_PHOTOS, "Match photos", "photos", "photo",
            default=5, free=1, pro=5,
            message="Your plan includes {count} per match.",
            free_display="1 per match", pro_display="5 per match",
        ),
        _switch(
            K.PERSON_MATCH_VIDEO_LINK, "Match video link",
            default=True, free=False, pro=True,
        ),
        _switch(
            K.PERSON_MATCH_GOAL_DETAILS, "Goal details",
            default=True, free=False, pro=True,
        ),
        _switch(
            K.PERSON_MATCH_CARD_DESIGNS, "Match share card designs",
            default=True, free=False, pro=True,
            free_display="Classic", pro_display="4 designs",
        ),
        # The player card (GET /matches/card/player). Free keeps Ultimate, so
        # every player has a card to share; Pro is the other four looks.
        _switch(
            K.PERSON_PLAYER_CARD_DESIGNS, "Player card designs",
            default=True, free=False, pro=True,
            free_display="Ultimate", pro_display="5 designs",
        ),
        _switch(
            K.PERSON_MATCH_REPORT, "Season report & export",
            default=True, free=False, pro=True,
        ),
        # Training (apps/training). The defaults are what everyone gets while
        # plans are off, and they are EVERYTHING OPEN: no routine cap, the
        # whole history, the Pro library (drills, routines, programs) and
        # every card design. Training ships before plans go live, so nothing
        # a player does today is gated.
        _limit(
            K.PERSON_TRAINING_ROUTINES, "Custom training routines",
            "routines", "routine",
            default=None, free=3, pro=None,
            message="Your plan includes {count}. Delete one to add another.",
            free_display="3 routines", pro_display="No limit",
        ),
        _limit(
            K.PERSON_TRAINING_HISTORY_DAYS, "Training history", "days", "day",
            default=None, free=90, pro=None,
            message="Your plan shows the last {count}.",
            free_display="90 days", pro_display="Full history",
        ),
        _switch(
            K.PERSON_TRAINING_PRO_LIBRARY, "Pro drills, routines & programs",
            default=True, free=False, pro=True,
        ),
        _switch(
            K.PERSON_TRAINING_CARD_DESIGNS, "Training share card designs",
            default=True, free=False, pro=True,
            free_display="Classic", pro_display="4 designs",
        ),
        _switch(
            K.PERSON_PROFILE_VIEWERS, "Who viewed your profile",
            default=False, free=False, pro=True,
            free_display="Count only", pro_display="Full list",
        ),
        _switch(
            K.PERSON_INSTANT_TRIAL_ALERTS, "Instant trial alerts",
            default=False, free=False, pro=True,
            free_display="Daily", pro_display="Instant",
        ),
        _switch(
            K.PERSON_APPLICATION_INSIGHTS, "Application insights",
            default=False, free=False, pro=True,
        ),
        _switch(
            K.PERSON_SCOUT_TOOLS, "Scout tools (coaches & scouts)",
            default=False, free=False, pro=True,
        ),
        # "(coaches & scouts)" like scout_tools, so a player reading /pricing
        # knows it isn't for them. Counts every entry on every list.
        _limit(
            K.PERSON_WATCHLIST_PLAYERS, "Watchlist players (coaches & scouts)",
            "players", "player",
            default=25, free=25, pro=None,
            message=(
                "Your plan includes {count} on your watchlists. Remove one to "
                "add another."
            ),
            free_display="25 players", pro_display="No limit",
        ),
        _limit(
            K.PERSON_MONTHLY_CREDITS, "Boost credits every month",
            "credits", "credit",
            default=0, free=0, pro=50,
        ),
        _switch(
            K.PERSON_PRO_BADGE, "Pro badge",
            default=False, free=False, pro=True,
        ),
    ),
    ORGANIZATION: (
        _limit(
            K.ORG_ACTIVE_TRIALS, "Active trials", "trials", "trial",
            default=None, free=2, pro=None,
            message=(
                "Your plan includes {count} at a time. Close one to open "
                "another."
            ),
        ),
        _limit(
            K.ORG_SQUADS, "Squads", "squads", "squad",
            default=50, free=2, pro=50,
            message="Your plan includes {count}.",
        ),
        _limit(
            K.ORG_MEMBERS, "Team members", "members", "member",
            default=50, free=3, pro=50,
            message=(
                "Your plan includes {count}, counting invites still waiting "
                "for an answer."
            ),
        ),
        _limit(
            K.ORG_BRANCHES, "Branches", "branches", "branch",
            default=None, free=1, pro=10,
            message="Your plan includes {count}.",
        ),
        _limit(
            K.ORG_PROGRAMS, "Programs on your page", "programs", "program",
            default=30, free=5, pro=30,
            message="Your plan includes {count} on your page.",
        ),
        _limit(
            K.ORG_FACILITY_PHOTOS, "Photos per branch", "photos", "photo",
            default=12, free=4, pro=12,
            message="Your plan includes {count} per branch.",
        ),
        _limit(
            K.ORG_FEATURED_PLAYERS, "Featured players", "players", "player",
            default=60, free=6, pro=60,
            message="Your plan lets you feature {count}.",
        ),
        _switch(
            K.ORG_APPLICANT_EXPORT, "Applicant download",
            default=True, free=False, pro=True,
            message=(
                "Downloading the applicant list isn't included in your plan."
            ),
        ),
        _switch(
            K.ORG_BULK_MESSAGES, "Message many applicants at once",
            default=True, free=False, pro=True,
            message=(
                "Messaging several applicants at once isn't included in your "
                "plan. You can still message them one by one, or post an "
                "announcement."
            ),
        ),
        _switch(
            K.ORG_ENQUIRY_TOOLS, "Enquiry export + reminders",
            default=False, free=False, pro=True,
        ),
        _limit(
            K.ORG_ANALYTICS_DAYS, "Analytics history", "days", "day",
            default=90, free=7, pro=90,
            message="Your plan shows the last {count}.",
            # The pricing table shows a bare limit otherwise: "7", "90".
            free_display="7 days", pro_display="90 days",
        ),
        _limit(
            K.ORG_MONTHLY_CREDITS, "Boost credits every month",
            "credits", "credit",
            default=0, free=0, pro=200,
        ),
        _switch(
            K.ORG_PRO_BADGE, "Pro badge",
            default=False, free=False, pro=True,
        ),
    ),
}

# In pricing order within each audience.
PLANS = (
    {"key": "player_free", "audience": PERSON, "name": "Free",
     "tier": FREE, "is_default": True},
    {"key": "player_pro", "audience": PERSON, "name": "Player Pro",
     "tier": PRO, "is_default": False},
    {"key": "club_free", "audience": ORGANIZATION, "name": "Free",
     "tier": FREE, "is_default": True},
    {"key": "club_pro", "audience": ORGANIZATION, "name": "Club Pro",
     "tier": PRO, "is_default": False},
)

# INR, in paise: 9900 is ₹99.
PRICES = (
    {"plan": "player_pro", "currency": "INR", "interval": "month", "amount": 9900},
    {"plan": "player_pro", "currency": "INR", "interval": "year", "amount": 79900},
    {"plan": "club_pro", "currency": "INR", "interval": "month", "amount": 99900},
    {"plan": "club_pro", "currency": "INR", "interval": "year", "amount": 799900},
)


# ---------------------------------------------------------------------
# What code may still ask this file at run time (rule 3)
# ---------------------------------------------------------------------

_BY_KEY = {
    feature["key"]: {**feature, "audience": audience}
    for audience, features in FEATURES.items()
    for feature in features
}


def code_feature(key):
    """This file's own entry for a key, with its audience. None if unknown."""
    return _BY_KEY.get(str(key))


def keys_for(audience) -> tuple:
    return tuple(feature["key"] for feature in FEATURES[audience])


def default_plan(audience) -> dict:
    """The seeded default plan of one audience, for when its row is missing."""
    return next(
        plan for plan in PLANS
        if plan["audience"] == audience and plan["is_default"]
    )


# ---------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------

def _fit(model, values) -> dict:
    """
    Only the values this model has a column for.

    A data migration passes HISTORICAL models. If a later phase adds a column
    to this catalog, the migration that ran before it must still work on a
    fresh database, where the column does not exist yet at that point.
    """
    names = {field.name for field in model._meta.concrete_fields}
    return {name: value for name, value in values.items() if name in names}


def _feature_values(feature, audience, order) -> dict:
    return {
        "audience": audience,
        "kind": feature["kind"],
        "name": feature["name"],
        "unit": feature["unit"],
        "unit_singular": feature["unit_singular"],
        "limit_message": feature["limit_message"],
        "enforced": True,
        "is_available": feature["is_available"],
        "default_enabled": feature["default_enabled"],
        "default_limit": feature["default_limit"],
        "show_on_pricing": True,
        "sort_order": order,
    }


def _differs(row, values) -> bool:
    return any(getattr(row, name) != value for name, value in values.items())


def _seed_features(Feature, reset, now, counts) -> dict:
    rows = {row.key: row for row in Feature.objects.all()}
    missing = []

    for audience, entries in FEATURES.items():
        for index, entry in enumerate(entries, start=1):
            values = _fit(Feature, _feature_values(entry, audience, index * 10))
            row = rows.get(entry["key"])
            if row is None:
                missing.append(Feature(key=entry["key"], **values))
            elif reset and _differs(row, values):
                Feature.objects.filter(pk=row.pk).update(**values, updated_at=now)
                counts["reset"] += 1

    if missing:
        Feature.objects.bulk_create(missing)
        counts["features"] = len(missing)
        rows.update({row.key: row for row in missing})
    return rows


def _seed_plans(Plan, reset, now, counts) -> dict:
    rows = {row.key: row for row in Plan.objects.all()}

    for index, entry in enumerate(PLANS, start=1):
        values = _fit(Plan, {
            "audience": entry["audience"],
            "name": entry["name"],
            "tier": entry["tier"],
            "is_default": entry["is_default"],
            "is_public": True,
            "sort_order": index * 10,
        })
        # One default per audience is a DB constraint, so whichever other plan
        # holds it has to let go first.
        other_default = Plan.objects.filter(
            audience=entry["audience"], is_default=True
        ).exclude(key=entry["key"])

        row = rows.get(entry["key"])
        if row is None:
            if entry["is_default"] and reset:
                other_default.update(is_default=False, updated_at=now)
            elif entry["is_default"] and other_default.exists():
                # The founder already moved the default elsewhere.
                values["is_default"] = False
            row = Plan(key=entry["key"], **values)
            Plan.objects.bulk_create([row])
            rows[entry["key"]] = row
            counts["plans"] += 1
        elif reset and _differs(row, values):
            if entry["is_default"]:
                other_default.update(is_default=False, updated_at=now)
            Plan.objects.filter(pk=row.pk).update(**values, updated_at=now)
            counts["reset"] += 1

    return rows


def _seed_plan_features(PlanFeature, plans, features, reset, counts):
    rows = {
        (row.plan_id, row.feature_id): row for row in PlanFeature.objects.all()
    }
    missing = []

    for plan_entry in PLANS:
        plan = plans[plan_entry["key"]]
        for entry in FEATURES[plan_entry["audience"]]:
            feature = features[entry["key"]]
            enabled, limit, display = entry["values"][plan_entry["tier"]]
            values = _fit(PlanFeature, {
                "enabled": enabled, "limit": limit, "display": display,
            })
            row = rows.get((plan.pk, feature.pk))
            if row is None:
                missing.append(
                    PlanFeature(plan=plan, feature=feature, **values)
                )
            elif reset and _differs(row, values):
                PlanFeature.objects.filter(pk=row.pk).update(**values)
                counts["reset"] += 1

    if missing:
        PlanFeature.objects.bulk_create(missing)
        counts["plan_features"] = len(missing)


def _seed_prices(PlanPrice, plans, reset, counts):
    for entry in PRICES:
        where = {
            "plan": plans[entry["plan"]],
            "currency": entry["currency"],
            "interval": entry["interval"],
        }
        rows = list(PlanPrice.objects.filter(**where))
        if not rows:
            PlanPrice.objects.bulk_create(
                [PlanPrice(**where, amount=entry["amount"], is_active=True)]
            )
            counts["prices"] += 1
        elif reset:
            # Any row at all, a switched-off one included, is the founder's
            # choice; only a reset brings the seeded price back.
            row = next((row for row in rows if row.is_active), rows[0])
            values = {"amount": entry["amount"], "is_active": True}
            if _differs(row, values):
                PlanPrice.objects.filter(pk=row.pk).update(**values)
                counts["reset"] += 1


def fill_blank_displays(PlanFeature) -> int:
    """
    Give every plan value whose pricing text is still BLANK the catalog's own
    text, and return how many rows were written.

    For a catalog that gained a ``display`` after it was seeded: the seed
    never touches an existing row, so without this an older database keeps
    showing the bare number. Only a blank one is filled, so a text an admin
    typed is never overwritten, and a second run writes nothing.

    Writes with update(), which sends no signals: the caller clears the cache.
    """
    filled = 0
    for plan_entry in PLANS:
        for entry in FEATURES[plan_entry["audience"]]:
            display = entry["values"][plan_entry["tier"]][2]
            if not display:
                continue
            filled += PlanFeature.objects.filter(
                plan__key=plan_entry["key"],
                feature__key=entry["key"],
                display="",
            ).update(display=display)
    return filled


def seed_catalog(Feature, Plan, PlanFeature, PlanPrice, BillingSettings,
                 reset=False) -> dict:
    """
    Create whatever the catalog names and the database does not have.

    NEVER overwrites a value an admin may have edited, unless ``reset=True``.
    A second run therefore changes nothing: the counts come back all zero.

    ``reset=True`` puts the catalog's own rows (features, plans, plan values,
    prices) back to what this file says. Rows this file does not name are left
    alone, and so are the three launch switches: resetting a price must not
    switch the plans off for everyone.

    Writes with bulk_create / update(), which send no model signals, so the
    caller clears the caches once instead of once per row (the management
    command does; the migration runs before anything is cached).
    """
    counts = {
        "features": 0, "plans": 0, "plan_features": 0, "prices": 0,
        "settings": 0, "reset": 0,
    }
    now = timezone.now()

    features = _seed_features(Feature, reset, now, counts)
    plans = _seed_plans(Plan, reset, now, counts)
    _seed_plan_features(PlanFeature, plans, features, reset, counts)
    _seed_prices(PlanPrice, plans, reset, counts)

    # Every switch on it starts off (the model's defaults).
    if not BillingSettings.objects.filter(pk=1).exists():
        BillingSettings.objects.bulk_create([BillingSettings(pk=1)])
        counts["settings"] = 1

    return counts
