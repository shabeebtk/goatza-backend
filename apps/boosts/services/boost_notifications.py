"""
Telling people about their boosts: ended (the lifecycle job) and stopped (the
lifecycle job, when the target went; the admin). A cancel by the owner sends
nothing: they did it.

WHO HEARS (``recipients``), always a PERSON (recipient_user), never an org's
shared inbox: a person's boost → that person; an organization's → the member
who started it, while they're still an active member holding
``billing.manage``, else every active ``billing.manage`` member (whoever can
act on a refund or start another). Deactivated or deletion-requested
accounts hear nothing.

Called after the change has committed; each notification is deduplicated per
(boost, person), so a second call sends nothing.
"""

import logging

from django.db.models import Count, Q

from apps.boosts.models import Boost, BoostView
from apps.notifications.services.notification_service import NotificationService
from apps.organization.permissions import OrgPermission, members_with_permission

logger = logging.getLogger(__name__)

ADMIN_STOPPED_SENTENCE = "Goatza stopped this boost."
TARGET_GONE_SENTENCE = "What you boosted isn't available any more."


def _active(user):
    return (
        user is not None
        and user.is_active
        and getattr(user, "deletion_requested_at", None) is None
    )


def recipients(boost) -> list:
    """The people who hear about ``boost`` (module docstring)."""
    if boost.user_id:
        return [boost.user] if _active(boost.user) else []

    managers = (
        members_with_permission(boost.organization, OrgPermission.BILLING_MANAGE)
        .filter(user__is_active=True, user__deletion_requested_at__isnull=True)
        .select_related("user")
    )
    if boost.created_by_id:
        starter = [m.user for m in managers if m.user_id == boost.created_by_id]
        if starter:
            return starter
    return [member.user for member in managers]


def results(boost) -> dict:
    """{reach, taps} so far: distinct viewers, and their tapped days."""
    return BoostView.objects.filter(boost=boost).aggregate(
        reach=Count("viewer_key", distinct=True),
        taps=Count("id", filter=Q(tapped=True)),
    )


def _reload(boost):
    return Boost.objects.select_related(
        "user", "organization", "organization__profile"
    ).get(pk=boost.pk)


def notify_ended(boost):
    """A boost ran its course: BOOST_ENDED with its reach and taps."""
    boost = _reload(boost)
    numbers = results(boost)
    sent = 0
    for person in recipients(boost):
        if NotificationService.boost_ended(
            boost, person, reach=numbers["reach"] or 0, taps=numbers["taps"] or 0,
        ) is not None:
            sent += 1
    return sent


def stopped_sentence(boost, reason_sentence=None) -> str:
    """Why it stopped, as one sentence ending in a full stop."""
    if boost.stop_reason == Boost.StopReason.ADMIN:
        return ADMIN_STOPPED_SENTENCE
    sentence = (reason_sentence or "").strip() or TARGET_GONE_SENTENCE
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."


def notify_stopped(boost, reason_sentence=None):
    """A boost was stopped: BOOST_STOPPED with the reason and the credits back
    (``refunded_credits``, what the refund really restored)."""
    boost = _reload(boost)
    sentence = stopped_sentence(boost, reason_sentence)
    sent = 0
    for person in recipients(boost):
        if NotificationService.boost_stopped(
            boost, person,
            reason_sentence=sentence, refunded=boost.refunded_credits,
        ) is not None:
            sent += 1
    return sent
