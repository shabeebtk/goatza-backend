"""
The boosts' background work: a boosted trial's one push, and the lifecycle
(ending boosts whose time is up, stopping boosts whose target went). The
Celery tasks in ``apps/boosts/tasks.py`` are one line each; the lifecycle is
also the ``run_boost_lifecycle`` command (the Render Cron fallback).
"""

import logging
from datetime import timedelta

from django.db.models import Count, F
from django.utils import timezone

from apps.accounts.models import User
from apps.boosts.models import Boost, TargetType
from apps.boosts.services import boost_service, eligibility
from apps.boosts.services.audience import Audience
from apps.boosts.services.boost_notifications import notify_ended, notify_stopped
from apps.notifications.models import Notification
from apps.notifications.services.notification_service import NotificationService
from apps.recruitments.distances import DEFAULT_MAX_DISTANCE_KM
from apps.recruitments.models import (
    RecruitmentApplication,
    TrialAlert,
    TrialAlertSettings,
)
from apps.recruitments.services.trial_match_service import TrialMatchService

logger = logging.getLogger(__name__)

# A player gets at most this many promoted-trial pushes in PROMOTED_WINDOW.
PROMOTED_PUSHES_PER_WEEK = 2
PROMOTED_WINDOW = timedelta(days=7)
# The most boosts one lifecycle run ends, and the most it checks.
LIFECYCLE_BATCH = 200


# ---------------------------------------------------------------------
# The trial push
# ---------------------------------------------------------------------

def push_trial(boost_id, now=None) -> int:
    """
    A boosted trial's ONE push to each player it fits; returns how many were
    written. Nothing when the boost is no longer active or the trial no
    longer eligible.

    WHO: ``TrialMatchService.find`` with the player's alert switch respected
    (alerts off → nothing, ever) and the boost's radius; then the PLAYER'S
    OWN alert radius must also cover them (their choice wins); then not a
    player who already has a TrialAlert for this trial (they've heard), who
    applied, or who had PROMOTED_PUSHES_PER_WEEK promoted pushes in the last
    7 days. Each push's dedup key is (boost, player): a redelivery writes
    nothing twice, and ``pushes_sent`` grows by what was really written.
    """
    now = now or timezone.now()
    boost = (
        Boost.objects.select_related("recruitment__organization")
        .filter(pk=boost_id, target_type=TargetType.TRIAL)
        .first()
    )
    if boost is None or boost.status != Boost.Status.ACTIVE or boost.ends_at <= now:
        return 0
    trial = boost.recruitment
    if not eligibility.target_ok(TargetType.TRIAL, trial, now).ok:
        return 0

    radius = Audience.from_json(boost.audience).radius_km
    matches = TrialMatchService.find(
        trial, now, respect_alert_settings=True, radius_km_override=radius,
    )
    if not matches:
        return 0

    ids = [m.user_id for m in matches]
    own_radius = dict(
        TrialAlertSettings.objects.filter(user_id__in=ids).values_list("user_id", "radius_km")
    )
    matches = [
        m for m in matches
        if m.distance_km is None
        or m.distance_km <= (own_radius.get(m.user_id) or DEFAULT_MAX_DISTANCE_KM)
    ]
    ids = [m.user_id for m in matches]
    if not ids:
        return 0

    heard = set(
        TrialAlert.objects.filter(recruitment=trial, user_id__in=ids)
        .values_list("user_id", flat=True)
    )
    applied = set(
        RecruitmentApplication.objects.filter(recruitment=trial, applicant_id__in=ids)
        .values_list("applicant_id", flat=True)
    )
    capped = {
        row["recipient_user_id"]
        for row in Notification.objects.filter(
            type=Notification.Type.PROMOTED_TRIAL,
            recipient_user_id__in=ids,
            created_at__gte=now - PROMOTED_WINDOW,
        ).values("recipient_user_id").annotate(n=Count("id"))
        if row["n"] >= PROMOTED_PUSHES_PER_WEEK
    }
    keep = [m for m in matches if m.user_id not in heard | applied | capped]
    users = User.objects.in_bulk([m.user_id for m in keep])

    written = 0
    for match in keep:
        player = users.get(match.user_id)
        if player is None:
            continue
        if NotificationService.promoted_trial(
            trial.organization, player, trial, match.reasons, boost.pk,
        ) is not None:
            written += 1

    if written:
        Boost.objects.filter(pk=boost.pk).update(pushes_sent=F("pushes_sent") + written)
    logger.info(
        "[BOOSTS] trial push | boost=%s matched=%s sent=%s", boost.pk, len(ids), written
    )
    return written


# ---------------------------------------------------------------------
# The lifecycle
# ---------------------------------------------------------------------

_TARGETS = (
    "recruitment__organization",
    "post__author_user",
    "post__author_org",
    "page_org__profile",
    "profile_user__profile",
)


def run_lifecycle(now=None, limit=LIFECYCLE_BATCH) -> dict:
    """
    1. ``end_due``: active boosts whose time is up → ended (claimed by a
       conditional update), each with BOOST_ENDED.
    2. Up to ``limit`` active boosts, least recently checked first: a target
       that no longer passes ``eligibility.target_ok`` → ``stop(reason=
       target_unavailable)`` (unused whole days back) and BOOST_STOPPED with
       the reason. Each checked boost's ``updated_at`` is stamped, so the
       next run checks the next ones.

    SAFE TO RUN TWICE: an ended or stopped boost is no longer active, and
    each notification is deduplicated per (boost, person). Delivery checks
    the target on every serve too, so a boost waiting for its check is never
    shown.
    """
    now = now or timezone.now()
    counts = {"ended": 0, "stopped": 0}

    for boost in boost_service.end_due(now, limit=limit):
        counts["ended"] += 1
        try:
            notify_ended(boost)
        except Exception:
            logger.exception("[BOOSTS] ended notification failed | boost=%s", boost.pk)

    rows = list(
        Boost.objects.filter(status=Boost.Status.ACTIVE, ends_at__gt=now)
        .select_related(*_TARGETS)
        .order_by("updated_at", "id")[:limit]
    )
    for row in rows:
        verdict = eligibility.target_ok(row.target_type, row.target, now)
        if verdict.ok:
            continue
        stopped = boost_service.stop(
            row, reason=Boost.StopReason.TARGET_UNAVAILABLE, now=now
        )
        if stopped is None:
            continue
        counts["stopped"] += 1
        try:
            notify_stopped(stopped, verdict.reason)
        except Exception:
            logger.exception("[BOOSTS] stopped notification failed | boost=%s", row.pk)

    checked = [row.pk for row in rows]
    if checked:
        Boost.objects.filter(pk__in=checked, status=Boost.Status.ACTIVE).update(
            updated_at=now
        )
    if counts["ended"] or counts["stopped"]:
        logger.info(
            "[BOOSTS] lifecycle | ended=%s stopped=%s", counts["ended"], counts["stopped"]
        )
    return counts
