"""
The lifecycle job (boosts.lifecycle / run_boost_lifecycle) and the boost
notifications: ended, stopped (the job, the admin), who hears, the links,
and a second run that does nothing.
"""

from datetime import timedelta
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.boosts.models import Boost
from apps.boosts.services import boost_service, event_service
from apps.boosts.services.boost_jobs import run_lifecycle
from apps.boosts.services.boost_notifications import (
    ADMIN_STOPPED_SENTENCE,
    recipients,
)
from apps.boosts.tests.base import BoostsTestBase
from apps.credits.services import credit_service
from apps.notifications.models import Notification
from apps.notifications.services.grouping_service import NotificationGroupingService
from apps.notifications.services.notification_service import (
    REMOVED_PUSH_BODY_MAX,
    boost_stopped_copy,
    build_notification_payload,
)
from apps.organization.models import OrganizationMember

ENDED = Notification.Type.BOOST_ENDED
STOPPED = Notification.Type.BOOST_STOPPED

ADMIN_STORAGES = {
    **settings.STORAGES,
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


class LifecycleTests(BoostsTestBase):

    def views(self, boost):
        event = {"boost_id": str(boost.pk), "surface": "feed", "kind": "impression"}
        tap = {**event, "kind": "tap"}
        event_service.record(self.actor(self.p1), [event, tap])
        event_service.record(self.actor(self.p3), [event])

    def test_an_ended_persons_boost_tells_them_its_reach_and_taps(self):
        boost = self.start("post", self.post(self.p2, "Match day"))
        self.views(boost)
        counts = run_lifecycle(now=boost.ends_at + timedelta(minutes=1))
        self.assertEqual(counts, {"ended": 1, "stopped": 0})
        boost.refresh_from_db()
        self.assertEqual(boost.status, Boost.Status.ENDED)
        self.assertEqual(boost.refunded_credits, 0)

        row = Notification.objects.get(type=ENDED)
        self.assertEqual(row.recipient_user_id, self.p2.pk)
        self.assertIsNone(row.actor_org_id)
        self.assertEqual(row.data["reach"], 2)
        self.assertEqual(row.data["taps"], 1)
        payload = build_notification_payload(row)
        self.assertEqual(payload["title"], "Your boost has ended")
        self.assertEqual(payload["body"], "Match day · 2 people reached · 1 tap")
        self.assertEqual(payload["url"], f"/settings/boosts/{boost.pk}")
        listed = NotificationGroupingService.group_notifications([row])[0]
        self.assertEqual(
            listed["text"], "Your boost has ended · Match day · 2 people reached · 1 tap"
        )

    def test_an_orgs_ended_boost_tells_the_member_who_started_it(self):
        boost = self.start("page", self.org)
        run_lifecycle(now=boost.ends_at + timedelta(minutes=1))
        row = Notification.objects.get(type=ENDED)
        self.assertEqual(row.recipient_user_id, self.owner.pk)
        self.assertEqual(row.actor_org_id, self.org.pk)
        self.assertEqual(
            build_notification_payload(row)["url"],
            f"/organization/admin/{self.org.pk}/boosts/{boost.pk}",
        )

    def test_when_the_starter_cant_manage_billing_every_manager_hears(self):
        boost = self.start("page", self.org)
        OrganizationMember.objects.filter(pk=self.owner_member.pk).update(
            permission_overrides={"revoke": ["billing.manage"]}
        )
        OrganizationMember.objects.filter(pk=self.coach_member.pk).update(
            permission_overrides={"grant": ["billing.manage"]}
        )
        OrganizationMember.objects.filter(pk=self.staff_member.pk).update(
            permission_overrides={"grant": ["billing.manage"]}
        )
        self.assertEqual(
            {user.pk for user in recipients(boost)}, {self.coach.pk, self.staff.pk}
        )
        run_lifecycle(now=boost.ends_at + timedelta(minutes=1))
        self.assertEqual(
            set(Notification.objects.filter(type=ENDED).values_list(
                "recipient_user_id", flat=True
            )),
            {self.coach.pk, self.staff.pk},
        )

    def test_a_deactivated_person_hears_nothing(self):
        boost = self.start("post", self.post(self.p2))
        User.objects.filter(pk=self.p2.pk).update(is_active=False)
        run_lifecycle(now=boost.ends_at + timedelta(minutes=1))
        self.assertFalse(Notification.objects.filter(type=ENDED).exists())

    def test_a_closed_trial_is_stopped_refunded_and_told(self):
        trial = self.trial(title="Closed Trial")
        boost = self.start("trial", trial)
        before = credit_service.balance(self.club_account)
        trial.status = "closed"
        trial.save(update_fields=["status"])

        counts = run_lifecycle(now=boost.starts_at + timedelta(hours=1))
        self.assertEqual(counts, {"ended": 0, "stopped": 1})
        boost.refresh_from_db()
        self.assertEqual(boost.status, Boost.Status.STOPPED)
        self.assertEqual(boost.stop_reason, Boost.StopReason.TARGET_UNAVAILABLE)
        self.assertEqual(boost.refunded_credits, 300 * 6 // 7)
        self.assertEqual(
            credit_service.balance(self.club_account), before + boost.refunded_credits
        )

        row = Notification.objects.get(type=STOPPED)
        self.assertEqual(row.recipient_user_id, self.owner.pk)
        self.assertEqual(row.data["refunded"], 257)
        payload = build_notification_payload(row)
        self.assertEqual(payload["title"], "Your boost was stopped")
        self.assertEqual(
            payload["body"],
            "Closed Trial · Only a published, open trial can be boosted. 257 "
            "credits are back in your wallet.",
        )
        self.assertEqual(
            payload["url"], f"/organization/admin/{self.org.pk}/boosts/{boost.pk}"
        )
        # The list row is the push body: it starts with WHICH boost.
        text = NotificationGroupingService._build_text(
            "boost_stopped", [], 1, data=row.data
        )
        self.assertEqual(text, payload["body"])

    def test_a_second_run_does_nothing(self):
        ended = self.start("post", self.post(self.p2))
        trial = self.trial()
        stopped = self.start("trial", trial)
        trial.status = "closed"
        trial.save(update_fields=["status"])

        soon = stopped.starts_at + timedelta(hours=1)
        self.assertEqual(run_lifecycle(now=soon), {"ended": 0, "stopped": 1})
        before = Notification.objects.count()
        self.assertEqual(run_lifecycle(now=soon), {"ended": 0, "stopped": 0})
        self.assertEqual(Notification.objects.count(), before)

        later = ended.ends_at + timedelta(minutes=1)
        self.assertEqual(run_lifecycle(now=later), {"ended": 1, "stopped": 0})
        before = Notification.objects.count()
        self.assertEqual(run_lifecycle(now=later), {"ended": 0, "stopped": 0})
        self.assertEqual(Notification.objects.count(), before)

    def test_stopping_runs_before_the_end(self):
        trial = self.trial()
        boost = self.start("trial", trial)
        trial.is_deleted = True
        trial.save(update_fields=["is_deleted"])
        call_command("run_boost_lifecycle", stdout=StringIO())
        boost.refresh_from_db()
        self.assertEqual(boost.status, Boost.Status.STOPPED)
        self.assertTrue(Notification.objects.filter(type=STOPPED).exists())

    def test_a_cancel_by_the_owner_sends_nothing(self):
        boost = self.start("post", self.post(self.p2))
        boost_service.cancel(self.actor(self.p2), boost.pk)
        run_lifecycle(now=boost.ends_at + timedelta(minutes=1))
        self.assertFalse(
            Notification.objects.filter(type__in=[ENDED, STOPPED]).exists()
        )

    def test_the_stopped_copy(self):
        self.assertEqual(
            boost_stopped_copy({"reason_sentence": "This trial is full.", "refunded": 0}),
            ("Your boost was stopped", "This trial is full."),
        )
        self.assertEqual(
            boost_stopped_copy({"reason_sentence": "This trial is full.", "refunded": 1}),
            ("Your boost was stopped",
             "This trial is full. 1 credit is back in your wallet."),
        )

    def _list_text(self, data):
        return NotificationGroupingService._build_text(
            "boost_stopped", [], 1, data=data
        )

    def test_the_stopped_copy_names_the_boost_first(self):
        data = {
            "title": "U17 Trial", "reason_sentence": "This trial is full.",
            "refunded": 120,
        }
        title, body = boost_stopped_copy(data)
        self.assertEqual(title, "Your boost was stopped")
        self.assertEqual(
            body, "U17 Trial · This trial is full. 120 credits are back in your wallet."
        )
        self.assertEqual(self._list_text(data), body)

    def test_nothing_back_leaves_the_credits_sentence_out(self):
        data = {"title": "U17 Trial", "reason_sentence": "This trial is full.",
                "refunded": 0}
        self.assertEqual(boost_stopped_copy(data)[1], "U17 Trial · This trial is full.")
        self.assertEqual(self._list_text(data), "U17 Trial · This trial is full.")

    def test_a_long_title_is_cut_never_the_sentences(self):
        sentences = (
            "What you boosted isn't available any more. 257 credits are back "
            "in your wallet."
        )
        data = {
            "title": "Kochi Football Academy " * 6,
            "reason_sentence": "What you boosted isn't available any more.",
            "refunded": 257,
        }
        body = boost_stopped_copy(data)[1]
        self.assertLessEqual(len(body), REMOVED_PUSH_BODY_MAX)
        self.assertTrue(body.startswith("Kochi Football Academy"))
        self.assertTrue(body.endswith(f"… · {sentences}"), body)
        self.assertEqual(self._list_text(data), body)

    def test_a_row_without_a_title_keeps_its_old_text(self):
        data = {"reason_sentence": "This trial is full.", "refunded": 2}
        self.assertEqual(
            self._list_text(data),
            "Your boost was stopped · This trial is full. 2 credits are back in "
            "your wallet.",
        )


@override_settings(STORAGES=ADMIN_STORAGES)
class AdminStopNotificationTests(BoostsTestBase):

    def setUp(self):
        super().setUp()
        self.admin_user = User.objects.create_superuser(
            email="root@example.com", password="pass1234", username="rootadmin",
        )
        self.client.force_login(self.admin_user)

    def test_an_admin_stop_sends_boost_stopped(self):
        boost = self.start("post", self.post(self.p2, "Against the rules"))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("admin:boosts_boost_changelist"),
                {"action": "stop_refund_in_full", "_selected_action": [str(boost.pk)]},
                follow=True,
            )
        self.assertEqual(response.status_code, 200)
        boost.refresh_from_db()
        self.assertEqual(boost.status, Boost.Status.STOPPED)
        self.assertEqual(boost.refunded_credits, 100)
        row = Notification.objects.get(type=STOPPED)
        self.assertEqual(row.recipient_user_id, self.p2.pk)
        self.assertEqual(
            build_notification_payload(row)["body"],
            f"Against the rules · {ADMIN_STOPPED_SENTENCE} 100 credits are back "
            f"in your wallet.",
        )
