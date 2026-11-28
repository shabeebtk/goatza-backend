"""
Enquiries over HTTP. Thin: read the request, call the service or selector,
shape the answer. Every refusal is ``{code, message}`` in ``data`` with field
errors in ``errors[field]`` (the page's error mixin).

  * The form — public, no account needed, NOT under /public/ (that prefix is
    the allow-list of anonymous READS; this is a write).
  * The inbox — X-Actor: organization, ``enquiries.manage``.
  * The download — the inbox's people, then ``org.enquiry_tools`` (Pro).
  * The email switch — the person's own, as themselves.
"""

import logging
from zoneinfo import ZoneInfo

from django.http import HttpResponse
from django.utils import timezone
from rest_framework.exceptions import ParseError

from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.enquiries.selectors.inbox_selectors import (
    export_rows,
    inbox_page,
    org_enquiry,
    unread_count,
)
from apps.enquiries.errors import enquiry_not_found
from apps.enquiries.serializers import enquiry_detail, inbox_item
from apps.enquiries.services.inbox_service import (
    EnquiryAlertPreferenceService,
    EnquiryInboxService,
    require_inbox,
)
from apps.enquiries.services.export_service import build_enquiries_workbook
from apps.enquiries.services.submit_service import EnquirySubmitService
from apps.enquiries.throttles import EnquiryExportThrottle, EnquirySubmitThrottle
from apps.orgpages.views.base import PageBaseView, PageErrorsMixin, body_of
from core.views.base_views import PublicAPIView
from utils.response import response_data
from utils.spreadsheets import XLSX_CONTENT_TYPE

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")


class EnquirySubmitAPIView(PageErrorsMixin, PublicAPIView):
    """
    POST /enquiries/submit/<org_username>
    → 201 {ok: true, enquiry: {program_name, location_name, phone_masked}}

    PublicAPIView's default is the 60/min public READ budget; this write has
    its own, 30/hour per IP for every caller.
    """

    throttle_classes = [EnquirySubmitThrottle]

    def post(self, request, org_username):
        try:
            payload = request.data
        except ParseError:
            payload = {}

        user = request.user if request.user.is_authenticated else None
        answer = EnquirySubmitService.submit(
            org_username,
            payload if isinstance(payload, dict) else {},
            user=user,
            actor=request.actor,
        )
        return response_data(
            success=True,
            message="Enquiry sent",
            data={"ok": True, "enquiry": answer},
            status_code=201,
        )


class EnquiryInboxAPIView(PageBaseView):
    """GET /enquiries/inbox ?status= &program_id= &location_id= &cursor="""

    def get(self, request):
        organization, _ = require_inbox(request.actor)
        now = timezone.now()
        page = inbox_page(organization, request.query_params, now=now)
        return response_data(
            success=True,
            data={
                "items": [inbox_item(enquiry, now) for enquiry in page["items"]],
                "next_cursor": page["next_cursor"],
                "counts": page["counts"],
            },
        )


class EnquiryExportAPIView(PageBaseView):
    """
    GET /enquiries/export ?status= &program_id= &location_id= &from= &to=
    → an .xlsx of the org's enquiries, newest first, at most 5,000 rows.

    ``enquiries.manage`` first, THEN ``org.enquiry_tools``: somebody who may
    not handle enquiries is told that, not offered a plan that wouldn't help
    them. A plan refusal is billing's own 403 (the error mixin maps it above
    everything else), which the client reads from the Blob, exactly as it does
    for the applicants download.

    20 a day per org (``enquiry_export``), drawn only by holders of
    ``enquiries.manage``.

    THE AUDIT TRAIL. One INFO line per download: the org, the member and the
    row count. Never a name, a phone number or an email.
    """

    throttle_classes = [EnquiryExportThrottle]

    def get(self, request):
        organization, member = require_inbox(request.actor)
        entitlements.require(
            entitlements.account_for_org(organization),
            FeatureKey.ORG_ENQUIRY_TOOLS,
        )

        rows = export_rows(organization, request.query_params)
        content = build_enquiries_workbook(rows)

        today = timezone.localtime(timezone.now(), IST).date().isoformat()
        filename = f"enquiries-{organization.username}-{today}.xlsx"

        logger.info(
            "enquiries | export | org=%s | member=%s | rows=%d",
            organization.id, member.id, len(rows),
        )

        response = HttpResponse(content, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class EnquiryUnreadCountAPIView(PageBaseView):
    """GET /enquiries/inbox/unread-count → {new: n}"""

    def get(self, request):
        organization, _ = require_inbox(request.actor)
        return response_data(success=True, data={"new": unread_count(organization)})


class EnquiryDetailAPIView(PageBaseView):
    """
    GET /enquiries/<uuid> · PATCH /enquiries/<uuid> {status?, notes?, follow_up_at?}

    ``follow_up_at``: an ISO time 1 minute to 90 days ahead sets a reminder
    (Pro, ``org.enquiry_tools``); null clears it (any plan).
    """

    def get(self, request, enquiry_id):
        organization, _ = require_inbox(request.actor)
        enquiry = org_enquiry(organization, enquiry_id)
        if enquiry is None:
            raise enquiry_not_found()
        return response_data(success=True, data=enquiry_detail(enquiry))

    def patch(self, request, enquiry_id):
        EnquiryInboxService.update(request.actor, enquiry_id, body_of(request))
        enquiry = org_enquiry(request.actor.organization, enquiry_id)
        return response_data(
            success=True, message="Enquiry saved", data=enquiry_detail(enquiry)
        )


class EnquiryAlertsAPIView(PageBaseView):
    """
    GET /enquiries/alerts?org_id= → {email}
    PATCH /enquiries/alerts {org_id, email} → {email}

    The person's own switch for enquiry emails from one org. As themselves
    (user actor), and only for an org where they hold enquiries.manage —
    anything else is 404.
    """

    def get(self, request):
        email = EnquiryAlertPreferenceService.get(
            request.actor, request.query_params.get("org_id")
        )
        return response_data(success=True, data={"email": email})

    def patch(self, request):
        email = EnquiryAlertPreferenceService.set(request.actor, body_of(request))
        return response_data(success=True, message="Saved", data={"email": email})
