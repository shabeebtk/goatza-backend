"""
What the boost endpoints answer — reads only.

THE BOOST PAYLOAD (one shape everywhere: start, list, detail, cancel, the
entry points):

  {id, target_type, target_id, title, status, stop_reason, days, credits,
   refunded_credits, starts_at, ends_at, ended_at, days_left,
   audience {radius_km, same_sport, who, center_label, sport_name},
   audience_estimate,
   target {name, subtitle, image},
   stats {impressions, reach, taps, pushes_sent, applications_from_taps,
          daily [{date, impressions, taps}]}}

``stats`` comes from ``boost_stats`` (BoostView rows); the list leaves the
daily breakdown out and reads the rest for the whole page in two queries.
"""

from django.db.models import Count, Q

from apps.billing.selectors.payment_selectors import decode_cursor, encode_cursor
from apps.boosts.models import Boost, BoostView, TargetType
from apps.boosts.services import boost_service
from apps.credits.services import credit_service

PAGE_SIZE = 20

ORG_TYPE_WORDS = {"club": "Club", "team": "Team", "academy": "Academy"}

_RELATED = (
    "recruitment", "recruitment__organization", "recruitment__organization__profile",
    "post", "post__author_user", "post__author_user__profile", "post__author_org",
    "post__author_org__profile",
    "page_org", "page_org__profile",
    "profile_user", "profile_user__profile",
)


def boosts_for_payload(queryset):
    """Everything a payload reads, joined in."""
    return queryset.select_related(*_RELATED).prefetch_related("post__media")


def _person_name(user):
    profile = getattr(user, "profile", None)
    return (getattr(profile, "name", "") or user.username or "").strip()


def _org_logo(org):
    profile = getattr(org, "profile", None)
    return getattr(profile, "logo", "") or ""


def target_preview(boost) -> dict:
    """A small card of what was boosted: ``{name, subtitle, image}``."""
    kind = boost.target_type
    if kind == TargetType.TRIAL and boost.recruitment_id:
        trial = boost.recruitment
        return {
            "name": trial.title,
            "subtitle": trial.organization.name,
            "image": _org_logo(trial.organization),
        }
    if kind == TargetType.POST and boost.post_id:
        post = boost.post
        media = sorted(post.media.all(), key=lambda item: item.order)
        image = ""
        if media:
            image = media[0].thumbnail_url or media[0].file_url
        if post.author_user_id:
            author = _person_name(post.author_user)
            image = image or getattr(post.author_user.profile, "profile_photo", "") or ""
        else:
            author = post.author_org.name
            image = image or _org_logo(post.author_org)
        return {
            "name": boost_service.title_of(TargetType.POST, post),
            "subtitle": author,
            "image": image,
        }
    if kind == TargetType.PAGE and boost.page_org_id:
        org = boost.page_org
        return {
            "name": org.name,
            "subtitle": ORG_TYPE_WORDS.get(org.type, ""),
            "image": _org_logo(org),
        }
    if kind == TargetType.PROFILE and boost.profile_user_id:
        user = boost.profile_user
        profile = getattr(user, "profile", None)
        return {
            "name": _person_name(user),
            "subtitle": getattr(profile, "headline", "") or "",
            "image": getattr(profile, "profile_photo", "") or "",
        }
    return {"name": boost.title, "subtitle": "", "image": ""}


def empty_stats(boost) -> dict:
    return {
        "impressions": 0,
        "reach": 0,
        "taps": 0,
        "pushes_sent": boost.pushes_sent,
        "applications_from_taps": 0 if boost.target_type == TargetType.TRIAL else None,
        "daily": [],
    }


def boost_stats(boost) -> dict:
    """The results of one boost, from its BoostView rows: a few aggregates."""
    from apps.recruitments.models import RecruitmentApplication

    views = BoostView.objects.filter(boost=boost)
    totals = views.aggregate(
        impressions=Count("id"),
        reach=Count("viewer_key", distinct=True),
        taps=Count("id", filter=Q(tapped=True)),
    )
    daily = [
        {"date": row["day"], "impressions": row["impressions"], "taps": row["taps"]}
        for row in views.values("day").annotate(
            impressions=Count("id"), taps=Count("id", filter=Q(tapped=True))
        ).order_by("day")
    ]

    applications = None
    if boost.target_type == TargetType.TRIAL:
        # Applications whose applicant tapped the promoted trial before
        # applying (any day of the boost).
        tappers = {}
        for viewer_key, tapped_at in views.filter(
            tapped=True, viewer_key__startswith="u:"
        ).values_list("viewer_key", "tapped_at"):
            user_id = viewer_key[2:]
            if tapped_at and (user_id not in tappers or tapped_at < tappers[user_id]):
                tappers[user_id] = tapped_at
        applications = 0
        if tappers and boost.recruitment_id:
            for applicant_id, applied_at in RecruitmentApplication.objects.filter(
                recruitment_id=boost.recruitment_id,
                applicant_id__in=list(tappers),
            ).values_list("applicant_id", "applied_at"):
                first_tap = tappers.get(str(applicant_id))
                if first_tap and applied_at and first_tap <= applied_at:
                    applications += 1

    return {
        "impressions": totals["impressions"] or 0,
        "reach": totals["reach"] or 0,
        "taps": totals["taps"] or 0,
        "pushes_sent": boost.pushes_sent,
        "applications_from_taps": applications,
        "daily": daily,
    }


def boost_payload(boost, stats=None) -> dict:
    audience = boost.audience or {}
    return {
        "id": str(boost.pk),
        "target_type": boost.target_type,
        "target_id": str(boost.target_id) if boost.target_id else None,
        "title": boost.title,
        "status": boost.status,
        "stop_reason": boost.stop_reason,
        "days": boost.days,
        "credits": boost.credits,
        "refunded_credits": boost.refunded_credits,
        "starts_at": boost.starts_at,
        "ends_at": boost.ends_at,
        "ended_at": boost.ended_at,
        # Shown: the day you are in counts (rounded up). The refund counts
        # whole unused days only (boost_service.whole_days_left).
        "days_left": (
            boost_service.days_left_shown(boost)
            if boost.status == Boost.Status.ACTIVE else 0
        ),
        "audience": {
            "radius_km": audience.get("radius_km"),
            "same_sport": audience.get("same_sport", True),
            "who": audience.get("who"),
            "center_label": audience.get("center_label") or "",
            "sport_name": audience.get("sport_name"),
        },
        "audience_estimate": boost.audience_estimate,
        "target": target_preview(boost),
        "stats": stats if stats is not None else empty_stats(boost),
    }


def _page_stats(boosts) -> dict:
    """``{boost id: stats without daily}`` for a page of boosts: one query."""
    ids = [boost.pk for boost in boosts]
    rows = (
        BoostView.objects.filter(boost_id__in=ids)
        .values("boost_id")
        .annotate(
            impressions=Count("id"),
            reach=Count("viewer_key", distinct=True),
            taps=Count("id", filter=Q(tapped=True)),
        )
    )
    found = {row["boost_id"]: row for row in rows}
    stats = {}
    for boost in boosts:
        row = found.get(boost.pk, {})
        stats[boost.pk] = {
            "impressions": row.get("impressions", 0),
            "reach": row.get("reach", 0),
            "taps": row.get("taps", 0),
            "pushes_sent": boost.pushes_sent,
            "applications_from_taps": None,
            "daily": [],
        }
    return stats


def boosts_page(account, status="active", cursor="") -> dict:
    """``{results, next_cursor}``: the account's boosts, newest first, 20 a
    page. ``status`` "active" or "past" (ended, cancelled, stopped)."""
    rows = Boost.objects.filter(**credit_service.account_fields(account))
    if status == "past":
        rows = rows.exclude(status=Boost.Status.ACTIVE)
    else:
        rows = rows.filter(status=Boost.Status.ACTIVE)
    cursor = (cursor or "").strip()
    if cursor:
        created_at, boost_id = decode_cursor(cursor)
        rows = rows.filter(
            Q(created_at__lt=created_at) | Q(created_at=created_at, id__lt=boost_id)
        )
    page = list(boosts_for_payload(rows).order_by("-created_at", "-id")[: PAGE_SIZE + 1])
    has_more = len(page) > PAGE_SIZE
    page = page[:PAGE_SIZE]
    stats = _page_stats(page)
    return {
        "results": [boost_payload(boost, stats[boost.pk]) for boost in page],
        "next_cursor": encode_cursor(page[-1]) if has_more and page else None,
    }


def boost_detail(account, boost_id) -> dict:
    boost = boost_service.own_boost(account, boost_id)
    boost = boosts_for_payload(Boost.objects.filter(pk=boost.pk)).get()
    return boost_payload(boost, boost_stats(boost))
