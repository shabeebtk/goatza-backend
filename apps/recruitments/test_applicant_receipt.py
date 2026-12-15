"""
The applicant's in-app "application sent" receipt.

Before it, a player's only proof that Apply worked was an email, which can
fail or land in spam. Now apply() also writes a notification to the player:
in-app only (no push to someone who just pressed the button), deduped per
player + trial so a withdraw-and-reapply doesn't repeat it, and skipped on an
auto-confirm trial, whose "you're confirmed" notification already says more.
"""

from unittest.mock import patch

from django.core.cache import cache

from apps.notifications.models import Notification
from apps.recruitments.services.application_service import ApplicationService
from apps.recruitments.test_emails import RecruitmentEmailFixture
from core.actor import Actor

RECEIPT = Notification.Type.RECRUITMENT_APPLICATION_STATUS


@patch("apps.recruitments.services.application_service.send_new_applicant_alert_email")
@patch("apps.recruitments.services.application_service.send_application_received_email")
class ApplicantReceiptTests(RecruitmentEmailFixture):

    def setUp(self):
        super().setUp()
        cache.clear()
        self.player = self._player(1)

    def _receipts(self):
        return Notification.objects.filter(type=RECEIPT, recipient_user=self.player)

    def test_applying_writes_one_receipt_to_the_player(self, *_mocks):
        application = self._apply(self.player)

        receipts = list(self._receipts())
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt.actor_org, self.org)
        self.assertEqual(receipt.recruitment, self.recruitment)
        self.assertEqual(receipt.data["to_status"], "applied")
        self.assertEqual(receipt.data["application_id"], str(application.id))
        self.assertEqual(
            receipt.dedup_key, f"application_sent:{self.player.id}:{self.recruitment.id}"
        )

    def test_the_receipt_is_never_pushed(self, *_mocks):
        with patch(
            "apps.notifications.services.notification_service._dispatch"
        ) as dispatch:
            self._apply(self.player)

        pushed_types = {call.args[0].type for call in dispatch.call_args_list}
        # The org's "new applicant" row may push; the player's receipt never.
        self.assertNotIn(RECEIPT, pushed_types)

    def test_a_reapply_after_withdrawing_does_not_repeat_it(self, *_mocks):
        application = self._apply(self.player)
        with self.captureOnCommitCallbacks(execute=True):
            ApplicationService.withdraw(
                Actor(actor_type="user", user=self.player), application.id
            )

        self._apply(self.player)

        self.assertEqual(self._receipts().count(), 1)

    def test_an_auto_confirm_trial_sends_no_receipt(self, *_mocks):
        self.recruitment.auto_confirm = True
        self.recruitment.save(update_fields=["auto_confirm"])

        self._apply(self.player)

        # The trial_confirmed notification is the player's word here.
        self.assertFalse(
            self._receipts().filter(data__to_status="applied").exists()
        )

    def test_a_failing_receipt_never_costs_the_application(self, *_mocks):
        with patch(
            "apps.recruitments.services.application_service.NotificationService"
            ".recruitment_application_status",
            side_effect=RuntimeError("db hiccup"),
        ):
            application = self._apply(self.player)

        self.assertIsNotNone(application.id)
        # The org was still told.
        self.assertTrue(
            Notification.objects.filter(
                type=Notification.Type.RECRUITMENT_APPLICATION,
            ).exists()
        )

    def test_the_receipt_reads_as_sent(self, *_mocks):
        from apps.notifications.services.notification_service import (
            RECRUITMENT_STATUS_COPY,
        )

        self.assertEqual(
            RECRUITMENT_STATUS_COPY["applied"],
            {"verb": "received your application", "body": "was sent"},
        )
