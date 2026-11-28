"""
Follow-up reminders: telling a member the enquiry they wanted to come back to
is due. ``send_due_follow_ups`` runs every 10 minutes
(``enquiries.send_follow_up_reminders`` / ``manage.py send_enquiry_follow_ups``).

DUE: ``follow_up_at`` set and passed, ``follow_up_sent_at`` null, the enquiry
still open (new or contacted), its org active and not suspended. 200 a run,
oldest first; the rest wait for the next tick.

CLAIMED ONCE. Each due row is claimed by a conditional UPDATE
(``follow_up_sent_at`` NULL → now, with ``follow_up_at`` unchanged since it
was read), and only the run whose UPDATE changed the row notifies. A
redelivered or overlapping run claims nothing twice; a reminder moved to a new
time between the read and the claim is left for its new time.

WHO IS TOLD: the member who set it (``follow_up_by``), if they are still an
active member holding ``enquiries.manage`` with an active account. Otherwise
every such holder in the org — the reminder is the club's, not lost with the
person who set it.

A reminder set while on Pro fires after a downgrade: it was set while allowed,
and nothing here reads a plan.

One enquiry's failure is logged with its id and the run carries on.
"""

import logging

from django.utils import timezone

from apps.enquiries.models import Enquiry
from apps.organization.models import OrganizationMember
from apps.organization.permissions import (
    OrgPermission,
    has_org_permission,
    members_with_permission,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 200
MANAGE = OrgPermission.ENQUIRIES_MANAGE


def due_follow_ups(now):
    return (
        Enquiry.objects
        .filter(
            follow_up_at__isnull=False,
            follow_up_sent_at__isnull=True,
            follow_up_at__lte=now,
            organization__is_active=True,
            organization__is_suspended=False,
        )
        .exclude(status__in=Enquiry.CLOSED_STATUSES)
        .order_by("follow_up_at", "id")
    )


def _usable(user):
    return (
        user is not None
        and user.is_active
        and user.deletion_requested_at is None
    )


def recipients_for(enquiry):
    """The setter if they can still handle enquiries, else every holder."""
    setter = enquiry.follow_up_by
    if (
        setter is not None
        and setter.status == OrganizationMember.Status.ACTIVE
        and has_org_permission(setter, MANAGE)
        and _usable(setter.user)
    ):
        return [setter.user]

    holders = (
        members_with_permission(enquiry.organization, MANAGE)
        .filter(user__is_active=True, user__deletion_requested_at__isnull=True)
        .select_related("user")
    )
    return [holder.user for holder in holders]


def _claim(enquiry_id, follow_up_at, now) -> bool:
    return bool(
        Enquiry.objects.filter(
            id=enquiry_id,
            follow_up_sent_at__isnull=True,
            follow_up_at=follow_up_at,
        ).update(follow_up_sent_at=now)
    )


def send_due_follow_ups(now=None) -> int:
    """Tell whoever is due. Returns how many reminders were sent."""
    from apps.notifications.services.notification_service import (
        NotificationService,
    )

    now = now or timezone.now()
    due = list(
        due_follow_ups(now).values_list("id", "follow_up_at")[:BATCH_SIZE]
    )

    sent = 0
    for enquiry_id, follow_up_at in due:
        try:
            if not _claim(enquiry_id, follow_up_at, now):
                continue
            enquiry = (
                Enquiry.objects
                .select_related("organization__profile", "follow_up_by__user")
                .get(id=enquiry_id)
            )
            for user in recipients_for(enquiry):
                NotificationService.enquiry_follow_up(enquiry, user)
            sent += 1
        except Exception:
            logger.error(
                "enquiries | follow-up failed | enquiry=%s", enquiry_id,
                exc_info=True,
            )
    return sent
