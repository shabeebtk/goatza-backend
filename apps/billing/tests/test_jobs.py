"""The three payment jobs: reconcile, renewal reminders, webhook-log purge."""

import io
from datetime import timedelta

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

from apps.billing import tasks
from apps.billing.models import ProviderEvent, Subscription
from apps.billing.payments.base import ProviderError
from apps.billing.services.subscription_jobs import (
    purge_provider_events,
    reconcile_subscriptions,
    send_renewal_reminders,
)
from apps.billing.tests.payments_base import PaymentsTestBase


class ReconcileTests(PaymentsTestBase):

    def run_job(self, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return reconcile_subscriptions(**kwargs)

    def age(self, row, **fields):
        Subscription.objects.filter(pk=row.pk).update(**fields)
        row.refresh_from_db()
        return row

    def test_a_stale_created_row_is_expired_when_the_provider_still_says_created(self):
        row = self.make_sub(self.p1, status="created")
        self.age(row, created_at=timezone.now() - timedelta(hours=25))
        counts = self.run_job()
        row.refresh_from_db()
        self.assertEqual(row.status, "expired")
        self.assertIsNotNone(row.ended_at)
        self.assertEqual(counts, {"expired": 1})

    def test_a_stale_created_row_the_provider_authorised_is_applied(self):
        row = self.make_sub(self.p1, status="created")
        self.age(row, created_at=timezone.now() - timedelta(hours=25))
        self.fake.set_state(row.provider_subscription_id, "active")
        self.run_job()
        row.refresh_from_db()
        self.assertEqual(row.status, "active")

    def test_a_fresh_created_row_is_left_alone(self):
        self.make_sub(self.p1, status="created")
        self.assertEqual(self.run_job(), {})
        self.assertEqual(self.fake.fetched, [])

    def test_a_row_not_synced_for_12_hours_is_refreshed(self):
        row = self.make_sub(self.p1)
        self.age(row, last_synced_at=timezone.now() - timedelta(hours=13))
        self.fake.set_state(row.provider_subscription_id, "pending")
        self.run_job()
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertGreater(row.last_synced_at, timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.sent_subjects(), ["We couldn't renew Player Pro"])

    def test_a_recently_synced_row_is_not_fetched(self):
        self.make_sub(self.p1)
        self.run_job()
        self.assertEqual(self.fake.fetched, [])

    def test_a_row_past_its_period_end_is_refreshed(self):
        row = self.make_sub(self.p1)
        self.age(row, current_period_end=timezone.now() - timedelta(minutes=5))
        new_end = timezone.now() + timedelta(days=30)
        self.fake.set_state(
            row.provider_subscription_id, "active",
            current_start=timezone.now(), current_end=new_end,
        )
        self.run_job()
        row.refresh_from_db()
        self.assertEqual(row.current_period_end, new_end)

    def test_a_scheduled_row_whose_start_has_come_is_fetched(self):
        row = self.make_sub(self.p1, status="authenticated",
                            starts_at=timezone.now() + timedelta(days=1))
        self.age(
            row, starts_at=timezone.now() - timedelta(hours=1),
            last_synced_at=timezone.now() - timedelta(hours=2),
        )
        self.fake.set_state(row.provider_subscription_id, "active",
                            current_end=timezone.now() + timedelta(days=30))
        self.run_job()
        row.refresh_from_db()
        self.assertEqual(row.status, "active")

    def test_a_switch_whose_old_subscription_was_not_cancelled_is_finished(self):
        old = self.make_sub(self.p1, interval="month")
        self.make_sub(self.p1, interval="year", status="authenticated",
                      starts_at=old.current_period_end, replaces=old)
        counts = self.run_job()
        old.refresh_from_db()
        self.assertTrue(old.cancel_at_period_end)
        self.assertIn((old.provider_subscription_id, True), self.fake.cancelled)
        self.assertEqual(counts.get("switch_finished"), 1)
        self.assertEqual(self.sent_subjects(), [])
        # A second run has nothing left to finish.
        self.fake.cancelled.clear()
        self.run_job()
        self.assertEqual(self.fake.cancelled, [])

    def test_at_most_the_limit(self):
        for user in (self.p1, self.p2, self.p3):
            row = self.make_sub(user)
            self.age(row, last_synced_at=timezone.now() - timedelta(days=1))
        self.run_job(limit=2)
        self.assertEqual(len(self.fake.fetched), 2)

    def test_a_provider_error_is_counted_and_the_run_goes_on(self):
        for user in (self.p1, self.p2):
            row = self.make_sub(user)
            self.age(row, last_synced_at=timezone.now() - timedelta(days=1))
        self.fake.fail_next = ProviderError("timeout", "Slow.")
        counts = self.run_job()
        self.assertEqual(counts, {"provider_error": 1, "synced": 1})

    def test_terminal_rows_are_never_fetched(self):
        row = self.make_sub(self.p1, status="completed")
        self.age(row, last_synced_at=timezone.now() - timedelta(days=3))
        self.run_job()
        self.assertEqual(self.fake.fetched, [])

    def test_the_command_and_the_task(self):
        out = io.StringIO()
        call_command("reconcile_subscriptions", stdout=out)
        self.assertIn("Subscriptions reconciled", out.getvalue())
        tasks.reconcile_subscriptions()


class RenewalReminderTests(PaymentsTestBase):

    def due(self, owner=None, days=2.5, **fields):
        row = self.make_sub(owner or self.p1, **fields)
        Subscription.objects.filter(pk=row.pk).update(
            next_charge_at=timezone.now() + timedelta(days=days)
        )
        row.refresh_from_db()
        return row

    def test_sent_once_per_charge_date(self):
        row = self.due()
        self.assertEqual(send_renewal_reminders(), 1)
        self.assertEqual(send_renewal_reminders(), 0)
        row.refresh_from_db()
        self.assertEqual(row.reminder_sent_for, row.next_charge_at)
        subjects = self.sent_subjects()
        self.assertEqual(len(subjects), 1)
        self.assertTrue(subjects[0].startswith("Player Pro renews on "))
        self.assertTrue(subjects[0].endswith(" for ₹99"))

        # The next period's charge date is a new reminder.
        Subscription.objects.filter(pk=row.pk).update(
            next_charge_at=row.next_charge_at + timedelta(hours=6)
        )
        self.assertEqual(send_renewal_reminders(), 1)

    def test_not_for_cancelled_pending_or_out_of_the_window(self):
        self.due(self.p1, cancel_at_period_end=True)
        self.due(self.p2, status="pending")
        self.due(self.p3, days=5)
        self.due(self.org, days=1)
        self.assertEqual(send_renewal_reminders(), 0)
        self.assertEqual(self.sent_subjects(), [])

    def test_a_club_s_reminder_goes_to_its_owners(self):
        self.due(self.org)
        send_renewal_reminders()
        self.assertEqual(self.sent_to("Club Pro renews"), [[self.owner.email]])

    def test_the_command_and_the_task(self):
        self.due()
        out = io.StringIO()
        call_command("send_renewal_reminders", stdout=out)
        self.assertIn("Renewal reminders sent: 1", out.getvalue())
        tasks.send_renewal_reminders()
        self.assertEqual(len(self.sent_subjects()), 1)


class PurgeEventsTests(PaymentsTestBase):

    def event(self, event_id, days_old, processed=True):
        received = timezone.now() - timedelta(days=days_old)
        return ProviderEvent.objects.create(
            provider="razorpay", account="primary", event_id=event_id,
            event_type="subscription.charged", payload={},
            received_at=received, processed_at=received if processed else None,
        )

    def test_only_old_processed_events_go(self):
        old = self.event("old", 200)
        recent = self.event("recent", 10)
        stuck = self.event("stuck", 200, processed=False)
        self.assertEqual(purge_provider_events(), 1)
        remaining = set(ProviderEvent.objects.values_list("pk", flat=True))
        self.assertEqual(remaining, {recent.pk, stuck.pk})
        self.assertNotIn(old.pk, remaining)
        self.assertEqual(purge_provider_events(), 0)

    def test_the_command_dry_run_and_the_task(self):
        self.event("old", 200)
        out = io.StringIO()
        call_command("purge_provider_events", "--dry-run", stdout=out)
        self.assertIn("Would delete 1", out.getvalue())
        self.assertEqual(ProviderEvent.objects.count(), 1)
        tasks.purge_provider_events()
        self.assertEqual(ProviderEvent.objects.count(), 0)


class ScheduleTests(PaymentsTestBase):

    def test_beat_entries(self):
        schedule = settings.CELERY_BEAT_SCHEDULE
        for name, task, expires in (
            ("billing.reconcile_subscriptions", tasks.reconcile_subscriptions, 1500),
            ("billing.send_renewal_reminders", tasks.send_renewal_reminders, 3600),
            ("billing.purge_provider_events", tasks.purge_provider_events, 3600),
        ):
            with self.subTest(name=name):
                self.assertEqual(schedule[name]["task"], task.name)
                self.assertEqual(task.name, name)
                self.assertEqual(schedule[name]["options"]["expires"], expires)
                self.assertTrue(task.acks_late)
