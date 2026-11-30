"""
Stopping the money when a person deletes their account
(apps/billing/services/account_closure.py), the two call sites, and the
Phase 3A catalog launch (billing 0005).
"""

import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.apps import apps as django_apps
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import (
    ANON_EMAIL_DOMAIN,
)
from apps.accounts.models import User
from apps.accounts.services.account_deletion_service import (
    confirm_account_deletion,
)
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.billing.models import (
    Feature,
    PlanFeature,
    Subscription,
    SubscriptionStatus,
)
from apps.billing.payments.base import ProviderError
from apps.billing.services.account_closure import end_billing_for_deleted_user
from apps.billing.tests.base import PlansMixin
from apps.billing.tests.payments_base import PaymentsTestBase
from apps.squads.tests.base import make_user
from rest_framework.test import APITestCase
from utils.transactional_emails import PAID_BY_DELETED_ACCOUNT_LINE

S = SubscriptionStatus
LAUNCHED = (
    FeatureKey.PERSON_PROFILE_VIEWERS,
    FeatureKey.PERSON_INSTANT_TRIAL_ALERTS,
    FeatureKey.PERSON_APPLICATION_INSIGHTS,
)


class AccountClosureTests(PaymentsTestBase):

    def setUp(self):
        super().setUp()
        self.leaver = make_user("leaver_closure")

    def deleted(self, user):
        User.objects.filter(pk=user.pk).update(
            is_active=False, deletion_requested_at=timezone.now()
        )

    def close(self, user):
        with self.captureOnCommitCallbacks(execute=True):
            return end_billing_for_deleted_user(user.id)

    def emails_with(self, text):
        return [c for c in self.emails.call_args_list if text in str(c)]

    # ---- their own ----

    def test_own_subscriptions_end_now_without_an_email(self):
        active = self.make_sub(owner=self.leaver, status="active")
        pending = self.make_sub(owner=self.leaver, status="pending")
        scheduled = self.make_sub(
            owner=self.leaver, status="authenticated",
            starts_at=self.now + timedelta(days=20),
        )
        created = self.make_sub(owner=self.leaver, status="created", register=False)
        Subscription.objects.filter(pk=created.pk).update(provider_subscription_id="")
        self.deleted(self.leaver)
        self.emails.reset_mock()

        counts = self.close(self.leaver)

        self.assertEqual(counts["own_cancelled"], 3)
        self.assertEqual(counts["own_expired"], 1)
        self.assertEqual(counts["failed"], 0)
        self.assertEqual(
            sorted(self.fake.cancelled),
            sorted(
                (row.provider_subscription_id, False)
                for row in (active, pending, scheduled)
            ),
        )
        now = timezone.now()
        for row in (active, pending, scheduled):
            row.refresh_from_db()
            self.assertEqual(row.status, S.CANCELLED)
            self.assertFalse(row.gives_access(now))
        active.refresh_from_db()
        self.assertLessEqual(active.current_period_end, now)

        created.refresh_from_db()
        self.assertEqual(created.status, S.EXPIRED)
        self.emails.assert_not_called()
        self.assertFalse(entitlements.is_enabled(
            entitlements.account_for_user(User.objects.get(pk=self.leaver.pk)),
            FeatureKey.PERSON_APPLICATION_INSIGHTS,
        ))

    def test_an_already_cancelled_row_inside_its_period_is_closed_without_a_call(self):
        row = self.make_sub(owner=self.leaver, status="cancelled")
        self.deleted(self.leaver)

        counts = self.close(self.leaver)

        self.assertEqual(counts["own_closed"], 1)
        self.assertEqual(self.fake.cancelled, [])
        row.refresh_from_db()
        self.assertFalse(row.gives_access(timezone.now()))

    # ---- a club's they paid for ----

    def test_a_clubs_plan_ends_at_period_end_and_its_owners_are_told(self):
        current = self.make_sub(owner=self.org, started_by=self.leaver)
        waiting = self.make_sub(
            owner=self.org, status="authenticated", started_by=self.leaver,
            starts_at=self.now + timedelta(days=30),
        )
        self.deleted(self.leaver)
        self.emails.reset_mock()

        counts = self.close(self.leaver)

        self.assertEqual(counts["org_ending"], 1)
        self.assertEqual(counts["org_cancelled"], 1)
        self.assertEqual(counts["club_emails"], 1)
        self.assertIn((current.provider_subscription_id, True), self.fake.cancelled)
        self.assertIn((waiting.provider_subscription_id, False), self.fake.cancelled)

        current.refresh_from_db()
        self.assertTrue(current.gives_access(timezone.now()))
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, S.CANCELLED)

        sent = self.emails_with(PAID_BY_DELETED_ACCOUNT_LINE)
        self.assertEqual(len(sent), 1)
        self.assertIn(self.owner.email, str(sent[0]))

    # ---- refusals ----

    def test_a_refused_cancel_still_live_is_logged_and_never_raised(self):
        row = self.make_sub(owner=self.leaver)
        self.deleted(self.leaver)
        self.fake.fail_next = ProviderError("bad_request", "Refused.")

        with self.assertLogs("apps.billing.services.account_closure", "ERROR"):
            counts = self.close(self.leaver)

        self.assertEqual(counts["still_live"], 1)
        self.assertIn(row.provider_subscription_id, self.fake.fetched)
        row.refresh_from_db()
        self.assertEqual(row.status, S.ACTIVE)

    def test_a_refused_cancel_already_cancelled_there_is_applied(self):
        row = self.make_sub(owner=self.leaver)
        self.deleted(self.leaver)
        self.fake.set_state(
            row.provider_subscription_id, "cancelled", ended_at=timezone.now()
        )
        self.fake.fail_next = ProviderError("bad_request", "Already cancelled.")

        counts = self.close(self.leaver)

        self.assertEqual(counts["own_cancelled"], 1)
        self.assertEqual(counts["still_live"], 0)
        row.refresh_from_db()
        self.assertEqual(row.status, S.CANCELLED)

    def test_a_second_run_changes_nothing(self):
        self.make_sub(owner=self.leaver)
        self.make_sub(owner=self.org, started_by=self.leaver)
        self.deleted(self.leaver)

        self.close(self.leaver)
        calls = list(self.fake.cancelled)
        emails = self.emails.call_count
        states = list(Subscription.objects.order_by("pk").values_list(
            "status", "current_period_end", "cancel_at_period_end"
        ))

        counts = self.close(self.leaver)

        self.assertFalse(any(counts.values()), counts)
        self.assertEqual(self.fake.cancelled, calls)
        self.assertEqual(self.emails.call_count, emails)
        self.assertEqual(
            list(Subscription.objects.order_by("pk").values_list(
                "status", "current_period_end", "cancel_at_period_end"
            )),
            states,
        )

    # ---- the call sites ----

    def test_confirming_deletion_queues_it_after_commit(self):
        target = "apps.billing.services.account_closure.end_billing_for_deleted_user"
        with patch(target) as ended:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                confirm_account_deletion(self.leaver, password="pass1234")
            ended.assert_not_called()
            for callback in callbacks:
                callback()
        ended.assert_called_once_with(str(self.leaver.id))

    def test_the_purge_calls_it_outside_the_accounts_transaction(self):
        User.objects.filter(pk=self.leaver.pk).update(
            is_active=False,
            deletion_requested_at=timezone.now() - timedelta(days=60),
        )
        outside = len(connection.atomic_blocks)
        depths = []

        def record(user_id):
            depths.append(len(connection.atomic_blocks))
            return {}

        target = (
            "apps.accounts.management.commands.purge_deleted_accounts"
            ".end_billing_for_deleted_user"
        )
        with patch(target, side_effect=record), patch.dict(
            os.environ, {"ACCOUNT_PURGE_AFTER_DAYS": "30"}
        ):
            call_command("purge_deleted_accounts", stdout=StringIO())

        self.assertEqual(depths, [outside])

    def test_the_purge_carries_on_when_it_raises(self):
        User.objects.filter(pk=self.leaver.pk).update(
            is_active=False,
            deletion_requested_at=timezone.now() - timedelta(days=60),
        )
        target = (
            "apps.accounts.management.commands.purge_deleted_accounts"
            ".end_billing_for_deleted_user"
        )
        with patch(target, side_effect=RuntimeError("provider down")), patch.dict(
            os.environ, {"ACCOUNT_PURGE_AFTER_DAYS": "30"}
        ), self.assertLogs(
            "apps.accounts.management.commands.purge_deleted_accounts", "ERROR"
        ):
            call_command("purge_deleted_accounts", stdout=StringIO())

        self.leaver.refresh_from_db()
        self.assertTrue(self.leaver.email.endswith(f"@{ANON_EMAIL_DOMAIN}"))


class Phase3ALaunchTests(PlansMixin, APITestCase):

    def availability(self):
        return dict(Feature.objects.values_list("key", "is_available"))

    def test_the_three_features_are_available_and_the_others_unchanged(self):
        available = self.availability()
        for key in LAUNCHED:
            self.assertTrue(available[str(key)], key)
        # Monthly credits left "Soon" with boosts (billing 0010, Phase 4B):
        # nothing in the catalog is "Soon" any more.
        self.assertTrue(available[str(FeatureKey.PERSON_MONTHLY_CREDITS)])
        self.assertTrue(available[str(FeatureKey.ORG_MONTHLY_CREDITS)])

    def test_the_migration_reverses_to_soon_and_ignores_missing_rows(self):
        from importlib import import_module

        migration = import_module(
            "apps.billing.migrations.0005_launch_phase3a_features"
        )
        before = self.availability()

        migration.back_to_soon(django_apps, None)
        after = self.availability()
        for key in LAUNCHED:
            self.assertFalse(after[str(key)], key)
        for key, value in before.items():
            if key not in {str(k) for k in LAUNCHED}:
                self.assertEqual(after[key], value, key)

        key = str(FeatureKey.PERSON_PROFILE_VIEWERS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()
        migration.launch(django_apps, None)
        after = self.availability()
        self.assertNotIn(str(FeatureKey.PERSON_PROFILE_VIEWERS), after)
        self.assertTrue(after[str(FeatureKey.PERSON_INSTANT_TRIAL_ALERTS)])
