"""The enquiry download (Pro, org.enquiry_tools): GET /enquiries/export."""

import io
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.conf import settings
from django.utils import timezone
from openpyxl import load_workbook

from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.enquiries.models import Enquiry
from apps.enquiries.services.export_service import HEADERS
from apps.enquiries.tests.base import EnquiryTestBase
from apps.enquiries.throttles import EnquiryExportThrottle
from apps.enquiries.views.enquiry_views import EnquiryExportAPIView
from apps.organization.models import OrganizationLocation
from apps.organization.permissions import DENIED_MESSAGES
from utils.spreadsheets import XLSX_CONTENT_TYPE

UTC = dt_timezone.utc


def at(*parts):
    return datetime(*parts, tzinfo=UTC)


class ExportTestBase(PlansMixin, EnquiryTestBase):

    def export(self, user=None, **params):
        return self.client.get(
            "/enquiries/export", params, **self._org_headers(user or self.owner)
        )

    def sheet(self, response):
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        return load_workbook(io.BytesIO(response.content)).active

    def rows(self, sheet):
        return [
            [cell.value for cell in row]
            for row in sheet.iter_rows(min_row=2)
        ]

    def column(self, sheet, header):
        index = HEADERS.index(header)
        return [row[index] for row in self.rows(sheet)]

    def enquiry_at(self, moment, **fields):
        enquiry = self.make_enquiry(**fields)
        Enquiry.objects.filter(id=enquiry.id).update(created_at=moment)
        return enquiry


class ExportAccessTests(ExportTestBase):

    def test_a_member_without_enquiries_manage_is_refused_before_the_plan(self):
        self.go_live()
        response = self.export(self.coach)
        self.assert_error(response, "forbidden", 403)
        self.assertEqual(response.data["message"], DENIED_MESSAGES["enquiries.manage"])

        self.grant(self.org, "club_pro")
        self.assert_error(self.export(self.coach), "forbidden", 403)

    def test_free_is_a_plan_refusal_in_json(self):
        self.go_live()
        self.make_enquiry()
        response = self.export()
        self.assertEqual(response["Content-Type"], "application/json")
        self.assert_plan_required(
            response, FeatureKey.ORG_ENQUIRY_TOOLS, plan="club_free", upgrade="club_pro"
        )

    def test_an_org_actor_is_required(self):
        self.client.force_authenticate(user=self.owner)
        self.assert_error(self.client.get("/enquiries/export"), "switch_to_org", 403)


class ExportFileTests(ExportTestBase):

    def setUp(self):
        super().setUp()
        self.go_live()
        self.grant(self.org, "club_pro")

    def test_the_columns_in_order_and_one_row(self):
        changer = self.staff_member
        enquiry = self.make_enquiry(
            player_name="Aarav Menon", player_age=9, guardian_name="Priya Menon",
            phone="+919876543210", phone_is_whatsapp=True, email="priya@example.com",
            program=self.program, program_name="U12 Football",
            location=self.branch, location_name="Main Ground",
            best_time=Enquiry.BestTime.EVENING, message="Trial this weekend?",
            notes="Called once", status=Enquiry.Status.CONTACTED,
            status_changed_at=at(2026, 3, 11, 4, 0), status_changed_by=changer,
            follow_up_at=at(2026, 3, 12, 4, 30), follow_up_by=changer,
        )
        # 10:35 UTC is 4:05 PM in Kolkata.
        Enquiry.objects.filter(id=enquiry.id).update(created_at=at(2026, 3, 10, 10, 35))

        sheet = self.sheet(self.export())
        self.assertEqual([cell.value for cell in sheet[1]], list(HEADERS))
        self.assertEqual(
            list(HEADERS),
            [
                "Received", "Status", "For", "Player name", "Age",
                "Parent or guardian", "Phone", "WhatsApp", "Email", "Program",
                "Branch", "Best time", "Message", "Team notes", "Status changed",
                "Changed by", "Follow-up",
            ],
        )
        self.assertEqual(
            self.rows(sheet),
            [[
                "10 Mar 2026, 4:05 PM", "Contacted", "Child", "Aarav Menon", "9",
                "Priya Menon", "+919876543210", "Yes", "priya@example.com",
                "U12 Football", "Main Ground", "Evening", "Trial this weekend?",
                "Called once", "11 Mar 2026, 9:30 AM", "Sam Staff",
                "12 Mar 2026, 10:00 AM",
            ]],
        )
        phone = sheet.cell(row=2, column=HEADERS.index("Phone") + 1)
        self.assertEqual(phone.number_format, "@")
        self.assertEqual(phone.data_type, "s")

    def test_blank_cells_for_what_was_never_set(self):
        self.make_enquiry(for_whom=Enquiry.ForWhom.SELF, guardian_name="", player_age=24)
        row = self.rows(self.sheet(self.export()))[0]
        values = dict(zip(HEADERS, row))
        self.assertEqual(values["For"], "Self")
        self.assertEqual(values["WhatsApp"], "No")
        for header in ("Best time", "Status changed", "Changed by", "Follow-up"):
            self.assertIn(values[header], ("", None), header)

    def test_every_cell_is_text_and_a_formula_is_never_live(self):
        self.make_enquiry(
            player_name='=HYPERLINK("http://evil","Click")',
            message="+1 call me", notes="@team", guardian_name="-dad",
        )
        sheet = self.sheet(self.export())
        for header, value in (
            ("Player name", '=HYPERLINK("http://evil","Click")'),
            ("Message", "+1 call me"),
            ("Team notes", "@team"),
            ("Parent or guardian", "-dad"),
        ):
            cell = sheet.cell(row=2, column=HEADERS.index(header) + 1)
            self.assertEqual(cell.value, value)
            self.assertEqual(cell.data_type, "s", header)
            self.assertTrue(cell.quotePrefix, header)
        # Every cell that has a value is a string, the age included.
        for cell in sheet[2]:
            if cell.value not in (None, ""):
                self.assertEqual(cell.data_type, "s", cell.coordinate)

    def test_newest_first_and_the_status_program_and_branch_filters(self):
        other_branch = OrganizationLocation.objects.create(
            organization=self.org, name="East Ground", city="Kochi", country_code="IN",
        )
        other_program = self.make_program("U16")
        base = timezone.now()
        self.enquiry_at(base - timedelta(hours=3), player_name="Old", program=self.program)
        self.enquiry_at(
            base - timedelta(hours=2), player_name="Joined", program=self.program,
            status=Enquiry.Status.JOINED,
        )
        self.enquiry_at(base - timedelta(hours=1), player_name="Other program", program=other_program)
        self.enquiry_at(base, player_name="East", location=other_branch)

        names = lambda **params: self.column(self.sheet(self.export(**params)), "Player name")
        self.assertEqual(names(), ["East", "Other program", "Joined", "Old"])
        self.assertEqual(names(status="joined"), ["Joined"])
        self.assertEqual(names(program_id=str(self.program.id)), ["Joined", "Old"])
        self.assertEqual(names(location_id=str(other_branch.id)), ["East"])
        self.assertEqual(
            names(program_id=str(self.program.id), status="new"), ["Old"]
        )

    def test_from_and_to_are_ist_calendar_days_both_inclusive(self):
        # 10 Mar 2026 in Kolkata runs from 9 Mar 18:30 UTC to 10 Mar 18:30 UTC.
        self.enquiry_at(at(2026, 3, 9, 18, 29, 59), player_name="Before")
        self.enquiry_at(at(2026, 3, 9, 18, 30), player_name="First minute")
        self.enquiry_at(at(2026, 3, 10, 18, 29, 59), player_name="Last second")
        self.enquiry_at(at(2026, 3, 10, 18, 30), player_name="After")

        names = lambda **params: self.column(self.sheet(self.export(**params)), "Player name")
        self.assertEqual(
            names(**{"from": "2026-03-10", "to": "2026-03-10"}),
            ["Last second", "First minute"],
        )
        self.assertEqual(
            names(**{"from": "2026-03-10"}), ["After", "Last second", "First minute"]
        )
        self.assertEqual(names(to="2026-03-09"), ["Before"])

    def test_a_bad_date_is_invalid(self):
        self.assert_error(self.export(**{"from": "10-03-2026"}), "invalid", field="from")
        self.assert_error(self.export(to="2026-02-30"), "invalid", field="to")
        self.assert_error(
            self.export(**{"from": "2026-03-10", "to": "2026-03-09"}), "invalid", field="to"
        )
        self.assert_error(self.export(status="spam"), "invalid", field="status")
        self.assert_error(self.export(program_id="nope"), "invalid", field="program_id")

    def test_at_most_the_cap_newest_first(self):
        base = timezone.now()
        for i in range(5):
            self.enquiry_at(base - timedelta(minutes=i), player_name=f"Kid {i}")
        with patch("apps.enquiries.selectors.inbox_selectors.EXPORT_MAX_ROWS", 3):
            names = self.column(self.sheet(self.export()), "Player name")
        self.assertEqual(names, ["Kid 0", "Kid 1", "Kid 2"])

    def test_the_cap_is_five_thousand(self):
        from apps.enquiries.selectors import inbox_selectors

        self.assertEqual(inbox_selectors.EXPORT_MAX_ROWS, 5000)

    def test_another_orgs_enquiries_are_never_in_the_file(self):
        other = self.make_org("Other", "otheracademy")
        self.make_enquiry(org=other, player_name="Theirs")
        self.make_enquiry(player_name="Ours")
        self.assertEqual(self.column(self.sheet(self.export()), "Player name"), ["Ours"])

    def test_the_filename(self):
        response = self.export()
        today = timezone.localtime(
            timezone.now(), timezone.get_fixed_timezone(330)
        ).date().isoformat()
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="enquiries-brightacademy-{today}.xlsx"',
        )

    def test_the_log_line_names_no_one(self):
        self.make_enquiry(
            player_name="Aarav Menon", guardian_name="Priya Menon",
            phone="+919876543210", email="priya@example.com",
        )
        with self.assertLogs("apps.enquiries.views.enquiry_views", "INFO") as logs:
            self.sheet(self.export())
        line = "\n".join(logs.output)
        self.assertIn(f"org={self.org.id}", line)
        self.assertIn(f"member={self.owner_member.id}", line)
        self.assertIn("rows=1", line)
        for secret in ("Aarav", "Priya", "+919876543210", "9876543210", "priya@example.com"):
            self.assertNotIn(secret, line)


class ExportThrottleTests(ExportTestBase):

    def test_the_scope_and_the_view_use_it(self):
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["enquiry_export"], "20/day"
        )
        self.assertEqual(EnquiryExportAPIView.throttle_classes, [EnquiryExportThrottle])
        self.assertEqual(EnquiryExportThrottle.scope, "enquiry_export")

    def test_only_holders_draw_from_the_orgs_bucket(self):
        throttle = EnquiryExportThrottle()
        org_id = str(self.org.id)
        self.assertEqual(throttle.org_ident(self.owner, org_id), f"org:{org_id}")
        self.assertEqual(throttle.org_ident(self.staff, org_id), f"org:{org_id}")
        # A member without enquiries.manage, and an outsider: their own bucket.
        self.assertEqual(throttle.org_ident(self.coach, org_id), f"{self.coach.pk}:org:{org_id}")
        self.assertEqual(throttle.org_ident(self.p1, org_id), f"{self.p1.pk}:org:{org_id}")

    def test_the_twenty_first_download_of_the_day_is_throttled(self):
        self.go_live()
        self.grant(self.org, "club_pro")
        for _ in range(20):
            self.assertEqual(self.export().status_code, 200)
        # Another holder shares the org's bucket.
        response = self.export(self.staff)
        self.assert_error(response, "throttled", 429)
