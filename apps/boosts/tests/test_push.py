"""
A boosted trial's one push (boosts.push_trial): who gets it, the caps, the
at-most-once, and the copy that always says Promoted.
"""

from datetime import timedelta

from django.utils import timezone

from apps.boosts.models import Boost
from apps.boosts.services.boost_jobs import push_trial
from apps.boosts.tests.base import THRISSUR, BoostsTestBase
from apps.notifications.models import Notification
from apps.notifications.services.grouping_service import NotificationGroupingService
from apps.notifications.services.notification_service import (
    build_notification_payload,
)
from apps.recruitments.models import TrialAlert, TrialAlertSettings

PROMOTED = Notification.Type.PROMOTED_TRIAL


class PushTests(BoostsTestBase):

    def setUp(self):
        super().setUp()
        self.trial_row = self.trial(title="U19 Open Trial")

    def pushed(self, boost=None):
        rows = Notification.objects.filter(type=PROMOTED)
        if boost is not None:
            rows = rows.filter(data__boost_id=str(boost.pk))
        return set(rows.values_list("recipient_user_id", flat=True))

    def boost(self, **options):
        return self.start("trial", self.trial_row, **options)

    def test_starting_a_trial_boost_pushes_the_players_it_fits(self):
        boost = self.boost()
        self.assertEqual(self.pushed(boost), {self.p1.pk, self.p2.pk, self.p3.pk})
        boost.refresh_from_db()
        self.assertEqual(boost.pushes_sent, 3)
        # Handed to the push worker, once per row.
        self.assertEqual(self.push.call_count, 3)

    def test_other_boost_types_push_nobody(self):
        self.start("post", self.post(self.p2))
        self.start("page", self.org)
        self.assertEqual(self.pushed(), set())

    def test_within_both_radii_the_players_choice_wins(self):
        near_default = self.person_at("thrissur_default", THRISSUR)   # ~66 km
        wide = self.person_at("thrissur_wide", THRISSUR)
        TrialAlertSettings.objects.create(user=wide, radius_km=100)
        boost = self.boost(radius_km=100)
        pushed = self.pushed(boost)
        self.assertIn(wide.pk, pushed)
        self.assertNotIn(near_default.pk, pushed)   # their own 50 km

        narrow_boost_player = self.person_at("thrissur_narrow", THRISSUR)
        TrialAlertSettings.objects.create(user=narrow_boost_player, radius_km=100)
        other = self.trial(title="Second Trial")
        second = self.start("trial", other, radius_km=50)
        self.assertNotIn(narrow_boost_player.pk, self.pushed(second))   # the boost's 50 km

    def test_alerts_off_is_never_pushed(self):
        TrialAlertSettings.objects.create(user=self.p1, enabled=False)
        self.assertNotIn(self.p1.pk, self.pushed(self.boost()))

    def test_already_alerted_and_applied_players_are_skipped(self):
        TrialAlert.objects.create(
            user=self.p1, recruitment=self.trial_row, channel="digest", score=50,
        )
        self.apply(self.trial_row, self.p2)
        self.assertEqual(self.pushed(self.boost()), {self.p3.pk})

    def test_two_promoted_pushes_a_week_at_most(self):
        for index in range(2):
            Notification.objects.create(
                type=PROMOTED, recipient_user=self.p1, actor_org=self.org,
                dedup_key=f"promoted_trial:old{index}:{self.p1.pk}", data={},
            )
        old = Notification.objects.create(
            type=PROMOTED, recipient_user=self.p2, actor_org=self.org,
            dedup_key=f"promoted_trial:older:{self.p2.pk}", data={},
        )
        Notification.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        Notification.objects.create(
            type=PROMOTED, recipient_user=self.p2, actor_org=self.org,
            dedup_key=f"promoted_trial:recent:{self.p2.pk}", data={},
        )
        pushed = self.pushed(self.boost())
        self.assertNotIn(self.p1.pk, pushed)      # 2 this week
        self.assertIn(self.p2.pk, pushed)         # 1 this week, 1 older

    def test_a_redelivery_sends_nothing_twice(self):
        boost = self.boost()
        before = Notification.objects.filter(type=PROMOTED).count()
        self.assertEqual(push_trial(boost.pk), 0)
        self.assertEqual(Notification.objects.filter(type=PROMOTED).count(), before)
        boost.refresh_from_db()
        self.assertEqual(boost.pushes_sent, 3)

    def test_nothing_once_the_boost_is_no_longer_active(self):
        boost = self.boost()
        Notification.objects.filter(type=PROMOTED).delete()
        Boost.objects.filter(pk=boost.pk).update(status=Boost.Status.CANCELLED)
        self.assertEqual(push_trial(boost.pk), 0)

    def test_nothing_once_the_trial_is_closed(self):
        boost = self.boost()
        Notification.objects.filter(type=PROMOTED).delete()
        self.trial_row.status = "closed"
        self.trial_row.save(update_fields=["status"])
        self.assertEqual(push_trial(boost.pk), 0)

    def test_the_copy_says_promoted_and_opens_the_trial(self):
        boost = self.boost()
        row = Notification.objects.get(type=PROMOTED, recipient_user=self.p1)
        self.assertEqual(row.dedup_key, f"promoted_trial:{boost.pk}:{self.p1.pk}")
        self.assertEqual(row.actor_org_id, self.org.pk)
        self.assertEqual(row.recruitment_id, self.trial_row.pk)
        self.assertEqual(row.data["boost_id"], str(boost.pk))
        self.assertEqual(row.data["recruitment_title"], "U19 Open Trial")

        payload = build_notification_payload(row)
        self.assertEqual(payload["title"], "Trial near you — U19 Open Trial")
        self.assertTrue(payload["body"].startswith("Bright Academy · Promoted"))
        self.assertIn("km", payload["body"])
        self.assertEqual(payload["url"], f"/recruitments/{self.trial_row.pk}")

        listed = NotificationGroupingService.group_notifications([row])[0]
        self.assertIn("Promoted", listed["text"])
        self.assertEqual(listed["url"], f"/recruitments/{self.trial_row.pk}")
