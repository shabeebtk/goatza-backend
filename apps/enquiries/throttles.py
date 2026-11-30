"""Throttles for the public enquiry form and the inbox download."""

from rest_framework.throttling import AnonRateThrottle

from apps.messaging.throttles import ActorScopedThrottle
from apps.organization.models import OrganizationMember
from apps.organization.permissions import OrgPermission, has_org_permission
from utils.validations import is_valid_uuid


class EnquirySubmitThrottle(AnonRateThrottle):
    """
    30/hour per IP on POST /enquiries/submit/<org_username> (``enquiry_submit``
    in DEFAULT_THROTTLE_RATES).

    PER IP FOR EVERY CALLER, signed in or not — the same key as
    ``apps.pwa.throttles.AppEventsThrottle``. A plain AnonRateThrottle returns
    no key for an authenticated request, so a signed-in caller would otherwise
    have no limit at all on an anonymous-friendly write. Every request counts,
    refused ones included — a typo, a missing field, a too_many_enquiries.

    GENEROUS ON PURPOSE. Families on one Wi-Fi and phones behind one carrier
    NAT share an address, and a QR poster at a trial day puts many parents at
    one ground in the same hour; at 10 an hour that crowd was refused.

    This is the coarse limit. The fine ones — the same phone at one org and
    across all orgs in 24 hours — are database checks in the submit service,
    and with the honeypot they do the real anti-spam work, because a family
    behind one NAT and a bot behind many addresses look nothing alike to an IP.
    """

    scope = "enquiry_submit"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class EnquiryExportThrottle(ActorScopedThrottle):
    """
    20/day on ``GET /enquiries/export``, per ORGANIZATION (``enquiry_export``).

    Every file carries families' names and phone numbers, so the allowance is
    the org's, not each member's: a club can't take 20 a day per handler.
    Only members holding ``enquiries.manage`` draw from the org's bucket — the
    rule ``org_invites`` and ``squad_invites`` use. A request is counted
    before the actor header is verified, so an outsider naming the org, or a
    member without the permission, gets a bucket of their own instead of
    spending the club's.
    """

    scope = "enquiry_export"

    def org_ident(self, user, org_id):
        member = (
            OrganizationMember.objects
            .filter(organization_id=org_id, user=user)
            .first()
            if is_valid_uuid(org_id)
            else None
        )
        if has_org_permission(member, OrgPermission.ENQUIRIES_MANAGE):
            return f"org:{org_id}"
        return super().org_ident(user, org_id)
