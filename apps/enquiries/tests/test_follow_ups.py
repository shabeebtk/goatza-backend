"""Follow-up reminders: setting and clearing one (PATCH), and the inbox."""

from datetime import timedelta

from django.utils import timezone

from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.enquiries.models import Enquiry
from apps.enquiries.tests.base import EnquiryTestBase


class FollowUpTestBase(PlansMixin, EnquiryTestBase):

    def setUp(self):
        super().setUp()
        self.go_live()
        self.enquiry = self.make_enquiry(
            player_name="Aarav Menon", program=self.program, program_name="U12 Football",
        )

    def pro(self):
        return self.grant(self.org, "club_pro")

    def ahead(self, **delta):
        return (timezone.now() + timedelta(**delta)).isoformat()

    def remind(self, user, value, enquiry=None, **extra):
        return self.inbox_patch(
            user, (enquiry or self.enquiry).id, {"follow_up_at": value, **extra}
        )

    def stored(self, enquiry=None):
        return Enquiry.objects.get(id=(enquiry or self.enquiry).id)


class SetAndClearTests(FollowUpTestBase):

    def test_setting_one_on_pro_records_the_member_and_clears_sent(self):
        self.pro()
        Enquiry.objects.filter(id=self.enquiry.id).update(
            follow_up_at=timezone.now() - timedelta(days=1),
            follow_up_sent_at=timezone.now() - timedelta(hours=20),
        )
        when = timezone.now() + timedelta(days=2)
        response = self.remind(self.staff, when.isoformat())
        self.assertEqual(response.status_code, 200, response.data)

        row = self.stored()
        self.assertEqual(row.follow_up_at, when)
        self.assertEqual(row.follow_up_by_id, self.staff_member.id)
        self.assertIsNone(row.follow_up_sent_at)

        data = response.data["data"]
        self.assertEqual(data["follow_up_at"], when.isoformat())
        self.assertEqual(data["follow_up_by_name"], "Sam Staff")
        self.assertIs(data["follow_up_due"], False)

    def test_an_offset_other_than_utc_is_read_as_that_moment(self):
        self.pro()
        when = (timezone.now() + timedelta(days=1)).replace(microsecond=0)
        local = timezone.localtime(when, timezone.get_fixed_timezone(330))
        self.assertEqual(self.remind(self.owner, local.isoformat()).status_code, 200)
        self.assertEqual(self.stored().follow_up_at, when)

    def test_setting_one_on_free_is_a_plan_refusal_and_writes_nothing(self):
        response = self.remind(self.staff, self.ahead(days=1))
        self.assert_plan_required(
            response, FeatureKey.ORG_ENQUIRY_TOOLS, plan="club_free", upgrade="club_pro"
        )
        self.assertIsNone(self.stored().follow_up_at)

    def test_a_plan_refusal_rolls_back_the_rest_of_the_patch(self):
        response = self.remind(self.staff, self.ahead(days=1), status="contacted")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.stored().status, Enquiry.Status.NEW)

    def test_clearing_is_allowed_on_free(self):
        Enquiry.objects.filter(id=self.enquiry.id).update(
            follow_up_at=timezone.now() + timedelta(days=1),
            follow_up_by=self.staff_member,
            follow_up_sent_at=timezone.now(),
        )
        response = self.remind(self.owner, None)
        self.assertEqual(response.status_code, 200, response.data)
        row = self.stored()
        self.assertIsNone(row.follow_up_at)
        self.assertIsNone(row.follow_up_by_id)
        self.assertIsNone(row.follow_up_sent_at)
        self.assertIsNone(response.data["data"]["follow_up_at"])
        self.assertIsNone(response.data["data"]["follow_up_by_name"])

    def test_out_of_range_or_malformed_times_are_invalid(self):
        self.pro()
        naive = (timezone.now() + timedelta(days=1)).replace(tzinfo=None).isoformat()
        for value in (
            self.ahead(hours=-1),          # past
            self.ahead(seconds=30),        # not more than a minute ahead
            self.ahead(days=90, minutes=5),  # more than 90 days
            naive,                         # no offset
            "tomorrow",
            "2026-13-40T10:00:00+05:30",
            123,
            True,
        ):
            response = self.remind(self.owner, value)
            self.assert_error(response, "invalid", field="follow_up_at")
        self.assertIsNone(self.stored().follow_up_at)

    def test_the_edges_of_the_range_are_allowed(self):
        self.pro()
        self.assertEqual(self.remind(self.owner, self.ahead(minutes=2)).status_code, 200)
        self.assertEqual(
            self.remind(self.owner, self.ahead(days=90, seconds=-30)).status_code, 200
        )

    def test_invalid_comes_before_the_plan(self):
        self.assert_error(
            self.remind(self.owner, self.ahead(days=200)), "invalid", field="follow_up_at"
        )

    def test_a_member_without_enquiries_manage_is_refused(self):
        self.pro()
        self.assert_error(self.remind(self.coach, self.ahead(days=1)), "forbidden", 403)


class ClosingTests(FollowUpTestBase):

    def set_unsent(self, enquiry=None):
        Enquiry.objects.filter(id=(enquiry or self.enquiry).id).update(
            follow_up_at=timezone.now() + timedelta(days=1),
            follow_up_by=self.staff_member,
        )

    def test_joined_and_not_interested_clear_an_unsent_reminder(self):
        other = self.make_enquiry(player_name="Diya")
        self.set_unsent()
        self.set_unsent(other)

        self.inbox_patch(self.owner, self.enquiry.id, {"status": "joined"})
        self.inbox_patch(self.owner, other.id, {"status": "not_interested"})

        for enquiry in (self.enquiry, other):
            row = self.stored(enquiry)
            self.assertIsNone(row.follow_up_at)
            self.assertIsNone(row.follow_up_by_id)

    def test_contacted_keeps_it(self):
        self.set_unsent()
        self.inbox_patch(self.owner, self.enquiry.id, {"status": "contacted"})
        self.assertIsNotNone(self.stored().follow_up_at)

    def test_a_reminder_that_already_fired_is_kept_as_history(self):
        fired = timezone.now() - timedelta(hours=1)
        Enquiry.objects.filter(id=self.enquiry.id).update(
            follow_up_at=fired, follow_up_by=self.staff_member,
            follow_up_sent_at=fired,
        )
        self.inbox_patch(self.owner, self.enquiry.id, {"status": "joined"})
        row = self.stored()
        self.assertEqual(row.follow_up_at, fired)
        self.assertEqual(row.follow_up_sent_at, fired)

    def test_one_set_in_the_same_patch_that_closes_is_cleared(self):
        self.pro()
        response = self.remind(self.owner, self.ahead(days=1), status="joined")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(self.stored().follow_up_at)
        self.assertEqual(self.stored().status, Enquiry.Status.JOINED)


class InboxFollowUpTests(FollowUpTestBase):

    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.due = self.make_enquiry(
            player_name="Due", program=self.program,
            follow_up_at=now - timedelta(minutes=5), follow_up_by=self.staff_member,
        )
        self.scheduled = self.make_enquiry(
            player_name="Scheduled", follow_up_at=now + timedelta(days=1),
            follow_up_by=self.owner_member,
        )
        self.fired = self.make_enquiry(
            player_name="Fired", follow_up_at=now - timedelta(hours=2),
            follow_up_sent_at=now - timedelta(hours=2),
        )

    def names(self, **params):
        data = self.inbox_get(self.owner, **params).data["data"]
        return [item["player_name"] for item in data["items"]], data["counts"]

    def test_due_and_scheduled_filters(self):
        names, counts = self.names(follow_up="due")
        self.assertEqual(names, ["Due"])
        self.assertEqual(counts["follow_ups_due"], 1)

        names, _ = self.names(follow_up="scheduled")
        self.assertEqual(names, ["Scheduled"])

        names, counts = self.names()
        self.assertEqual(len(names), 4)
        self.assertEqual(counts["follow_ups_due"], 1)

        self.assert_error(self.inbox_get(self.owner, follow_up="late"), "invalid", field="follow_up")

    def test_the_due_count_follows_the_filters_but_not_the_status(self):
        _, counts = self.names(program_id=str(self.make_program("U16").id))
        self.assertEqual(counts["follow_ups_due"], 0)
        _, counts = self.names(program_id=str(self.program.id))
        self.assertEqual(counts["follow_ups_due"], 1)
        _, counts = self.names(status="joined")
        self.assertEqual(counts["follow_ups_due"], 1)

    def test_the_item_and_detail_fields(self):
        items = {
            item["player_name"]: item
            for item in self.inbox_get(self.owner).data["data"]["items"]
        }
        self.assertIs(items["Due"]["follow_up_due"], True)
        self.assertEqual(items["Due"]["follow_up_by_name"], "Sam Staff")
        self.assertEqual(items["Due"]["follow_up_at"], self.due.follow_up_at.isoformat())

        self.assertIs(items["Scheduled"]["follow_up_due"], False)
        self.assertEqual(items["Scheduled"]["follow_up_by_name"], "Olive Owner")

        self.assertIs(items["Fired"]["follow_up_due"], False)
        self.assertIsNone(items["Fired"]["follow_up_by_name"])

        self.assertIsNone(items["Aarav Menon"]["follow_up_at"])
        self.assertIsNone(items["Aarav Menon"]["follow_up_by_name"])
        self.assertIs(items["Aarav Menon"]["follow_up_due"], False)

        detail = self.inbox_get(self.owner, f"{self.due.id}").data["data"]
        self.assertIs(detail["follow_up_due"], True)
        self.assertEqual(detail["follow_up_by_name"], "Sam Staff")
