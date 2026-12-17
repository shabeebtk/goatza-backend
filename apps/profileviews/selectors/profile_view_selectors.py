"""
What a person sees of who viewed their profile. Reads only; the views decide
who may ask (the person themselves) and whether the list is locked (Free sees
the numbers, Pro sees who).

THE WINDOW is 7, 30 or 90 Asia/Kolkata days ending today (90 by default), on
the row's ``day``.

DROPPED ENTIRELY, always (``visible_views``), judged NOW rather than when the
view happened:

  * a person's view whose person is gone (no longer linked, or inactive:
    deactivated, suspended, waiting to be deleted);
  * a viewer blocked in either direction, today;
  * an organization's view whose organization is inactive or suspended.

SHOWN ANONYMISED (``_anonymised``) when any of these is true:

  * the viewer was browsing privately (``is_private``) — only rows recorded
    before the option was removed on 16 Dec 2026; new rows are never private;
  * it is a person's view and the viewer was a minor then, or is one now;
  * it is a person's view and the profile's owner is a minor. An adult
    looking at a child's profile is never named to the child, and the child
    is never shown a list of named adults.

ORGANIZATIONS ARE NEVER ANONYMISED: who at the club looked is exactly what a
player wants to know, and an organization can't browse privately.

An anonymised item never carries a user id, an org id or a username: only
its kind and place ("A coach from Kerala", "A player on Goatza").

Only signed-in views exist here at all: link previews, crawlers and the
logged-out public profile never call the record endpoint.
"""

import base64
import binascii
import json
from datetime import datetime, timedelta

from django.db.models import Case, Count, IntegerField, Max, Q, TextField, When
from django.db.models.functions import Cast

from apps.moderation.services.block_services import BlockService
from apps.profileviews.days import view_day, window_start
from apps.profileviews.errors import invalid_cursor, invalid_days
from apps.profileviews.models import CLUB_KINDS, ProfileView, ViewerKind
from apps.sports.models import UserSport
from core.actor import Actor
from utils.validations import is_valid_uuid

WINDOWS = (7, 30, 90)
DEFAULT_DAYS = 90
PAGE_SIZE = 20
TOP_PLACES = 3

# "A coach from Kerala" — the subject of an anonymised label.
ANONYMOUS_SUBJECTS = {
    ViewerKind.CLUB: "A club",
    ViewerKind.TEAM: "A team",
    ViewerKind.ACADEMY: "An academy",
    ViewerKind.PLAYER: "A player",
    ViewerKind.COACH: "A coach",
    ViewerKind.SCOUT: "A scout",
    ViewerKind.OTHER: "Someone",
}


# ---------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------

def parse_days(raw):
    """7, 30 or 90; 90 when absent; anything else is ``invalid_days``."""
    if raw is None or str(raw).strip() == "":
        return DEFAULT_DAYS
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        raise invalid_days()
    if days not in WINDOWS:
        raise invalid_days()
    return days


def encode_cursor(group):
    raw = json.dumps([group["last_viewed_at"].isoformat(), group["latest_id"]])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(value):
    try:
        padded = value + "=" * (-len(value) % 4)
        last_viewed_at, latest_id = json.loads(base64.urlsafe_b64decode(padded))
        last_viewed_at = datetime.fromisoformat(last_viewed_at)
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError):
        raise invalid_cursor()
    if last_viewed_at.tzinfo is None or not is_valid_uuid(str(latest_id)):
        raise invalid_cursor()
    return last_viewed_at, str(latest_id).lower()


# ---------------------------------------------------------------------
# The rows anyone may be shown
# ---------------------------------------------------------------------

def visible_views(user, start_day):
    """
    ``user``'s profile views since ``start_day``, without the ones that are
    dropped entirely (module docstring). One query for the block list (cached
    per person by BlockService), then a queryset.
    """
    blocked = BlockService.blocked_ids(Actor(actor_type="user", user=user))

    rows = ProfileView.objects.filter(profile=user, day__gte=start_day).filter(
        Q(viewer_org__isnull=True, viewer_user__is_active=True)
        | Q(
            viewer_org__isnull=False,
            viewer_org__is_active=True,
            viewer_org__is_suspended=False,
        )
    )
    if blocked["user_ids"]:
        # A person's own view; the org they act for is judged on its own.
        rows = rows.exclude(
            viewer_org__isnull=True, viewer_user_id__in=blocked["user_ids"]
        )
    if blocked["org_ids"]:
        rows = rows.exclude(viewer_org_id__in=blocked["org_ids"])
    return rows


# ---------------------------------------------------------------------
# Numbers (Free and Pro alike)
# ---------------------------------------------------------------------

def summary(user, days, now=None) -> dict:
    """
    ``{total, unique_viewers, by_kind, top_places, trend}`` for the window:
    four aggregate queries (plus the block list), no Python over the rows.

    ``total`` counts viewer-days: one viewer on three days is three.
    """
    start = window_start(days, now)
    rows = visible_views(user, start).order_by()

    totals = rows.aggregate(
        total=Count("id"),
        unique_viewers=Count("viewer_key", distinct=True),
    )

    per_kind = dict(
        rows.values("viewer_kind")
        .annotate(n=Count("id"))
        .values_list("viewer_kind", "n")
    )
    by_kind = {
        "clubs": sum(per_kind.get(kind, 0) for kind in CLUB_KINDS),
        "coaches": per_kind.get(ViewerKind.COACH, 0),
        "scouts": per_kind.get(ViewerKind.SCOUT, 0),
        "players": per_kind.get(ViewerKind.PLAYER, 0),
        "others": per_kind.get(ViewerKind.OTHER, 0),
    }

    top_places = [
        {"place": row["place"], "count": row["count"]}
        for row in (
            rows.exclude(place="")
            .values("place")
            .annotate(count=Count("id"))
            .order_by("-count", "place")[:TOP_PLACES]
        )
    ]

    per_day = dict(
        rows.values("day").annotate(n=Count("id")).values_list("day", "n")
    )
    today = view_day(now)
    trend = []
    day = start
    while day <= today:
        trend.append({"date": day.isoformat(), "count": per_day.get(day, 0)})
        day += timedelta(days=1)

    return {
        "total": totals["total"] or 0,
        "unique_viewers": totals["unique_viewers"] or 0,
        "by_kind": by_kind,
        "top_places": top_places,
        "trend": trend,
    }


def counts(user, now=None) -> dict:
    """The profile entry's numbers, in one aggregate (plus the block list):
    viewer-days in the last 7 and 90 days, and those by clubs in 90."""
    last_week = window_start(7, now)
    totals = visible_views(user, window_start(90, now)).order_by().aggregate(
        last_7_days=Count("id", filter=Q(day__gte=last_week)),
        last_90_days=Count("id"),
        clubs_90_days=Count("id", filter=Q(viewer_kind__in=CLUB_KINDS)),
    )
    return {key: value or 0 for key, value in totals.items()}


# ---------------------------------------------------------------------
# Who (Pro)
# ---------------------------------------------------------------------

def viewers(user, days, cursor="", limit=PAGE_SIZE, now=None) -> dict:
    """
    ``{results, next_cursor}``: one item per viewer, newest last view first.

    Grouped by (viewer_key, is_private), so a private visit never merges
    with a named one: merging would name the private visits. A group is
    anonymised as a whole when any of its rows says the viewer was a minor.

    Three queries after the block list: the groups (HAVING does the cursor),
    their latest rows with the viewer's profile, and the primary sport of
    named people without a headline. The cursor is opaque: base64 of the
    last group's ``last_viewed_at`` and its latest row's id. UUIDv7 ids sort
    by time, so the largest id in a group is its latest row.
    """
    start = window_start(days, now)
    groups = (
        visible_views(user, start)
        .order_by()
        .values("viewer_key", "is_private")
        .annotate(
            last_viewed_at=Max("created_at"),
            latest_id=Max(Cast("id", TextField())),
            views=Count("id"),
            any_minor=Max(
                Case(
                    When(viewer_is_minor=True, then=1),
                    default=0,
                    output_field=IntegerField(),
                )
            ),
        )
    )

    cursor = (cursor or "").strip()
    if cursor:
        last_viewed_at, latest_id = decode_cursor(cursor)
        groups = groups.filter(
            Q(last_viewed_at__lt=last_viewed_at)
            | Q(last_viewed_at=last_viewed_at, latest_id__lt=latest_id)
        )

    page = list(groups.order_by("-last_viewed_at", "-latest_id")[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]

    rows = {
        str(row.pk): row
        for row in ProfileView.objects.filter(
            pk__in=[group["latest_id"] for group in page]
        ).select_related("viewer_user__profile", "viewer_org__profile")
    }

    owner_is_minor = None
    plan = []
    for group in page:
        row = rows.get(group["latest_id"])
        if row is None:
            # Purged between the two queries.
            continue
        is_person = row.viewer_org_id is None
        hidden = group["is_private"]
        if is_person and not hidden:
            if owner_is_minor is None:
                owner_is_minor = user.is_minor
            hidden = bool(
                group["any_minor"]
                or row.viewer_is_minor
                or row.viewer_user.is_minor
                or owner_is_minor
            )
        plan.append((group, row, hidden))

    sports = _primary_sports([
        row.viewer_user_id
        for _, row, hidden in plan
        if not hidden
        and row.viewer_org_id is None
        and not _headline(row.viewer_user)
    ])

    return {
        "results": [
            _item(group, row, hidden, sports) for group, row, hidden in plan
        ],
        "next_cursor": encode_cursor(page[-1]) if has_more and page else None,
    }


def _headline(user):
    profile = getattr(user, "profile", None)
    return (getattr(profile, "headline", "") or "").strip()


def _primary_sports(user_ids) -> dict:
    if not user_ids:
        return {}
    return dict(
        UserSport.objects
        .filter(user_id__in=user_ids, is_primary=True)
        .values_list("user_id", "sport__name")
    )


def anonymous_label(kind, place) -> str:
    """"A coach from Kerala", "A player on Goatza"."""
    subject = ANONYMOUS_SUBJECTS.get(kind, ANONYMOUS_SUBJECTS[ViewerKind.OTHER])
    return f"{subject} from {place}" if place else f"{subject} on Goatza"


def _item(group, row, hidden, sports) -> dict:
    item = {
        "id": str(row.pk),
        "kind": row.viewer_kind,
        "is_private": hidden,
        "name": None,
        "username": None,
        "avatar": None,
        "subtitle": None,
        "target_type": None,
        "label": None,
        "place": row.place or None,
        "views": group["views"],
        "last_viewed_at": group["last_viewed_at"],
    }

    if hidden:
        item["label"] = anonymous_label(row.viewer_kind, row.place)
        return item

    if row.viewer_org_id is not None:
        organization = row.viewer_org
        profile = getattr(organization, "profile", None)
        item.update(
            name=organization.name,
            username=organization.username,
            avatar=(getattr(profile, "logo", "") or None),
            subtitle=organization.get_type_display(),
            target_type="organization",
            label=organization.name,
        )
        return item

    person = row.viewer_user
    profile = getattr(person, "profile", None)
    name = (getattr(profile, "name", "") or person.username or "").strip()
    item.update(
        name=name,
        username=person.username,
        avatar=(getattr(profile, "profile_photo", "") or None),
        subtitle=(
            _headline(person) or sports.get(person.pk) or None
        ),
        target_type="user",
        label=name,
    )
    return item
