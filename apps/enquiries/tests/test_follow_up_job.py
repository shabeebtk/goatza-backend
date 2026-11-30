"""The follow-up reminder job: who is told, once, and what the push says."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

from apps.billing.services.grant_service import end_grant
from apps.billing.tests.base import PlansMixin
from apps.enquiries.models import Enquiry
from apps.enquiries.services import follow_up_service
from apps.enquiries.services.follow_up_service import send_due_follow_ups
from apps.enquiries.tests.base import EnquiryTestBase
from apps.notifications.models import Notification
from apps.notifications.services.deeplink_service import build_notification_url
from apps.notifications.services.grouping_service import NotificationGroupingService
from apps.notifications.services.notification_service import (
    NotificationService,
    build_notification_payload,
)
from apps.organization.models import OrganizationMember

FOLLOW_UP = Notification.Type.ENQUIRY_FOLLOW_UP


class FollowUpJobTestBase(PlansMixin, EnquiryTestBase):

    def due(self, minutes_ago=5, **fields):
        fields.setdefault("player_name", "Aarav Menon")
        fields.setdefault("program", self.program)
        fields.setdefault("program_name", "U12 Football")
        fields.setdefault("phone", "+919876543210")
        fields.setdefault("follow_up_by", self.staff_member)
        fields.setdefault(
            "follow_up_at", timezone.now() - timedelta(minutes=minutes_ago)
        )
        return self.make_enquiry(**fields)

    def run_job(self, now=None):
        with self.captureOnCommitCallbacks(execute=True):
            return send_due_follow_ups(now=now or timezone.now())

    def told(self, enquiry=None):
        rows = Notification.objects.filter(type=FOLLOW_UP)
        if enquiry is not None:
            rows = rows.filter(data__enquiry_id=str(enquiry.id))
        return set(rows.values_list("recipient_user_id", flat=True))


class WhoIsToldTests(FollowUpJobTestBase):

    def test_a_due_reminder_tells_the_setter_once_with_the_right_copy(self):
        enquiry = self.due()
        self.assertEqual(self.run_job(), 1)

        notification = Notification.objects.get(type=FOLLOW_UP)
        self.assertEqual(notification.recipient_user_id, self.staff.id)
        self.assertIsNone(notification.recipient_org_id)
        self.assertEqual(notification.actor_org_id, self.org.id)
        self.assertEqual(self.pushes(), 1)

        payload = build_notification_payload(notification)
        self.assertEqual(payload["title"], "Follow up: Aarav Menon")
        self.assertEqual(payload["body"], "U12 Football · you asked to be reminded")
        url = f"/organization/admin/{self.org.id}/enquiries/{enquiry.id}"
        self.assertEqual(payload["url"], url)
        self.assertEqual(build_notification_url(notification), url)

        stamp = int(enquiry.follow_up_at.timestamp())
        self.assertEqual(
            notification.dedup_key,
            f"enquiry_follow_up:{enquiry.id}:{stamp}:{self.staff.id}",
        )
        self.assertEqual(notification.data["enquiry_id"], str(enquiry.id))
        self.assertEqual(notification.data["player_name"], "Aarav Menon")
        self.assertEqual(notification.data["program_name"], "U12 Football")

        # Never a phone number or an age.
        blob = f"{notification.data} {payload['title']} {payload['body']}"
        for secret in ("+919876543210", "9876543210", "player_age"):
            self.assertNotIn(secret, blob)
        self.assertNotIn("10", f"{payload['title']} {payload['body']}")

        self.assertIsNotNone(Enquiry.objects.get(id=enquiry.id).follow_up_sent_at)

    def test_a_general_enquiry_reads_enquiry(self):
        self.due(program=None, program_name="")
        self.run_job()
        payload = build_notification_payload(Notification.objects.get(type=FOLLOW_UP))
        self.assertEqual(payload["body"], "Enquiry · you asked to be reminded")

    def test_the_list_text(self):
        text = NotificationGroupingService._build_text(
            "enquiry_follow_up", [], 0,
            data={"player_name": "Aarav Menon", "program_name": "U12 Football"},
        )
        self.assertEqual(
            text, "Follow up: Aarav Menon · U12 Football · you asked to be reminded"
        )

    def test_a_setter_who_left_hands_it_to_every_holder(self):
        # A second holder, so "every holder" is more than one person.
        OrganizationMember.objects.filter(id=self.coach_member.id).update(
            permission_overrides={"grant": ["enquiries.manage"]}
        )
        enquiry = self.due()
        OrganizationMember.all_objects.filter(id=self.staff_member.id).update(
            status=OrganizationMember.Status.REMOVED
        )
        self.run_job()
        self.assertEqual(self.told(enquiry), {self.owner.id, self.coach.id})

    def test_a_setter_who_lost_enquiries_manage_hands_it_to_every_holder(self):
        enquiry = self.due()
        OrganizationMember.objects.filter(id=self.staff_member.id).update(
            permission_overrides={"revoke": ["enquiries.manage"]}
        )
        self.run_job()
        self.assertEqual(self.told(enquiry), {self.owner.id})

    def test_a_setter_whose_account_is_closing_hands_it_on(self):
        enquiry = self.due()
        type(self.staff).objects.filter(id=self.staff.id).update(
            deletion_requested_at=timezone.now(), is_active=False
        )
        self.run_job()
        self.assertEqual(self.told(enquiry), {self.owner.id})

    def test_no_setter_at_all_tells_every_holder(self):
        enquiry = self.due(follow_up_by=None)
        self.run_job()
        self.assertEqual(self.told(enquiry), {self.owner.id, self.staff.id})


class WhenNothingHappensTests(FollowUpJobTestBase):

    def test_a_closed_enquiry_is_never_told_or_claimed(self):
        for status in (Enquiry.Status.JOINED, Enquiry.Status.NOT_INTERESTED):
            self.due(status=status, player_name=status)
        self.assertEqual(self.run_job(), 0)
        self.assertFalse(Notification.objects.filter(type=FOLLOW_UP).exists())
        self.assertFalse(Enquiry.objects.filter(follow_up_sent_at__isnull=False).exists())

    def test_a_contacted_enquiry_is_still_open(self):
        enquiry = self.due(status=Enquiry.Status.CONTACTED)
        self.run_job()
        self.assertEqual(self.told(enquiry), {self.staff.id})

    def test_a_suspended_or_inactive_org_is_skipped(self):
        self.due()
        self.org.is_suspended = True
        self.org.save(update_fields=["is_suspended"])
        self.assertEqual(self.run_job(), 0)

        self.org.is_suspended = False
        self.org.is_active = False
        self.org.save(update_fields=["is_suspended", "is_active"])
        self.assertEqual(self.run_job(), 0)
        self.assertFalse(Notification.objects.filter(type=FOLLOW_UP).exists())
        self.assertIsNone(Enquiry.objects.get().follow_up_sent_at)

    def test_one_still_ahead_waits(self):
        self.due(minutes_ago=-30)
        self.assertEqual(self.run_job(), 0)

    def test_a_second_run_sends_nothing(self):
        self.due()
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.run_job(), 0)
        self.assertEqual(Notification.objects.filter(type=FOLLOW_UP).count(), 1)
        self.assertEqual(self.pushes(), 1)

    def test_a_reminder_moved_between_the_read_and_the_claim_is_not_claimed(self):
        enquiry = self.due()
        read_at = enquiry.follow_up_at
        Enquiry.objects.filter(id=enquiry.id).update(
            follow_up_at=timezone.now() + timedelta(days=1)
        )
        self.assertFalse(follow_up_service._claim(enquiry.id, read_at, timezone.now()))
        self.assertIsNone(Enquiry.objects.get(id=enquiry.id).follow_up_sent_at)

    def test_two_hundred_a_run_oldest_first(self):
        old = self.due(minutes_ago=60, player_name="Oldest")
        self.due(minutes_ago=5, player_name="Newer")
        with patch.object(follow_up_service, "BATCH_SIZE", 1):
            self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.told(old), {self.staff.id})
        self.assertEqual(Notification.objects.filter(type=FOLLOW_UP).count(), 1)


class DowngradeAndFailureTests(FollowUpJobTestBase):

    def test_a_reminder_set_on_pro_fires_after_a_downgrade(self):
        self.go_live()
        grant = self.grant(self.org, "club_pro")
        enquiry = self.make_enquiry(player_name="Aarav Menon", program=self.program)
        when = timezone.now() + timedelta(hours=2)
        response = self.inbox_patch(self.staff, enquiry.id, {"follow_up_at": when.isoformat()})
        self.assertEqual(response.status_code, 200, response.data)

        with self.captureOnCommitCallbacks(execute=True):
            end_grant(grant)

        self.assertEqual(self.run_job(now=when + timedelta(minutes=1)), 1)
        self.assertEqual(self.told(enquiry), {self.staff.id})

    def test_one_failure_does_not_stop_the_rest(self):
        broken = self.due(minutes_ago=30, player_name="Broken")
        fine = self.due(minutes_ago=10, player_name="Fine")
        real = NotificationService.enquiry_follow_up

        def flaky(enquiry, user):
            if enquiry.id == broken.id:
                raise RuntimeError("push service down")
            return real(enquiry, user)

        with patch.object(NotificationService, "enquiry_follow_up", side_effect=flaky), \
                self.assertLogs("apps.enquiries.services.follow_up_service", "ERROR") as logs:
            self.assertEqual(self.run_job(), 1)

        self.assertIn(str(broken.id), "\n".join(logs.output))
        self.assertEqual(self.told(fine), {self.staff.id})
        self.assertEqual(self.told(broken), set())


class CommandTaskAndScheduleTests(FollowUpJobTestBase):

    def test_the_command(self):
        self.due()
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("send_enquiry_follow_ups", stdout=out)
        self.assertIn("Enquiry follow-ups sent: 1", out.getvalue())
        self.assertEqual(len(self.told()), 1)

    def test_the_task_and_the_beat_entry(self):
        from apps.enquiries.tasks import send_follow_up_reminders

        self.assertEqual(send_follow_up_reminders.name, "enquiries.send_follow_up_reminders")
        self.assertTrue(send_follow_up_reminders.acks_late)

        entry = settings.CELERY_BEAT_SCHEDULE["enquiries.send_follow_up_reminders"]
        self.assertEqual(entry["task"], "enquiries.send_follow_up_reminders")
        self.assertEqual(entry["options"]["expires"], 540)
        self.assertEqual(str(entry["schedule"]._orig_minute), "*/10")

        self.due()
        with self.captureOnCommitCallbacks(execute=True):
            send_follow_up_reminders()
        self.assertEqual(len(self.told()), 1)
