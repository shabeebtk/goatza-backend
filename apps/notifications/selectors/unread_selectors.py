"""
The unread notifications waiting in the accounts a person is NOT acting as.

Notifications are routed per account on purpose: a recruitment application goes
to the ORG's inbox, an enquiry or an accepted squad invite to the MANAGER's
personal one. So somebody running a club always has an inbox they are not
looking at. The routing stays; this is how each account learns about the other.
"""

from django.db.models import Count

from apps.notifications.models import Notification
from apps.organization.services.organization_service import OrganizationService


def other_accounts_unread(user, actor):
    """
    ``[{kind, id, name, username, unread}]`` (+ ``logo`` for an org), zeros
    included: the client decides what is worth showing.

      * acting as the person: every org they can switch to;
      * acting as an org: their own personal account.

    ``user`` is the logged-in person (``request.user``): an org actor carries
    no user of its own.

    The unread rule is the one ``count`` uses, so the number shown here is the
    number they find after switching.
    """
    if actor.is_org:
        profile = getattr(user, "profile", None)
        return [{
            "kind": "user",
            "id": str(user.id),
            "name": (profile.name if profile else "") or user.username,
            "username": user.username,
            "unread": Notification.objects.filter(
                recipient_user=user, is_read=False
            ).count(),
        }]

    # The account switcher's own list. Every active member may read the org's
    # inbox (the list view has no permission beyond acting as the org), so
    # there is nothing more to filter by, except a suspended org: nobody can
    # act as it (core.actor), so its inbox can't be opened.
    organizations = list(
        OrganizationService.get_user_organizations(user).filter(
            is_suspended=False
        )
    )
    if not organizations:
        return []

    # One grouped query for all of them. order_by() clears any default
    # ordering, which would otherwise join the GROUP BY.
    unread = dict(
        Notification.objects
        .filter(recipient_org__in=organizations, is_read=False)
        .order_by()
        .values_list("recipient_org")
        .annotate(total=Count("id"))
    )

    return [
        {
            "kind": "organization",
            "id": str(organization.id),
            "name": organization.name,
            "username": organization.username,
            "logo": getattr(
                getattr(organization, "profile", None), "logo", ""
            ) or "",
            "unread": unread.get(organization.id, 0),
        }
        for organization in organizations
    ]
