from unittest.mock import patch

from apps.badges.services.badge_service import BadgeService
from apps.badges.tests.base import BadgesTestBase
from apps.notifications.models import Notification
from apps.notifications.services.deeplink_service import build_notification_url
from apps.notifications.services.grouping_service import NotificationGroupingService
from apps.notifications.services.notification_service import (
    NotificationService,
    badge_earned_copy,
    build_notification_payload,
)


class BadgeEarnedNotificationTests(BadgesTestBase):

    def earn(self):
        return NotificationService.badge_earned(
            self.player, badge_key="sessions", name="Committed", tier="silver",
            icon="mdi:calendar-check",
        )

    def test_the_type_and_data(self):
        self.assertEqual(Notification.Type.BADGE_EARNED, "badge_earned")
        notification = self.earn()
        self.assertEqual(notification.type, "badge_earned")
        self.assertEqual(notification.recipient_user, self.player)
        self.assertIsNone(notification.actor_user)
        self.assertIsNone(notification.actor_org)
        self.assertEqual(
            notification.data,
            {"badge_key": "sessions", "name": "Committed", "tier": "silver",
             "icon": "mdi:calendar-check"},
        )

    def test_the_copy_and_the_list_text(self):
        self.assertEqual(
            badge_earned_copy({"name": "Committed", "tier": "silver"}),
            ("Badge earned", "Committed · Silver"),
        )
        self.assertEqual(badge_earned_copy({"name": "Hours in", "tier": "gold"})[1], "Hours in · Gold")
        notification = self.earn()
        payload = build_notification_payload(notification)
        self.assertEqual((payload["title"], payload["body"]), ("Badge earned", "Committed · Silver"))
        text = NotificationGroupingService._build_text(
            notification.type, [], 0, data=notification.data
        )
        self.assertEqual(text, "Badge earned · Committed · Silver")

    def test_the_deep_link(self):
        self.assertEqual(build_notification_url(self.earn()), "/badges")

    def test_no_push(self):
        with patch("apps.notifications.services.notification_service._dispatch") as dispatch, \
                patch("apps.notifications.services.fcm_service.FCMService.send_to_user") as fcm:
            with self.captureOnCommitCallbacks(execute=True):
                self.earn()
        dispatch.assert_not_called()
        fcm.assert_not_called()

    def test_one_per_tier(self):
        self.assertIsNotNone(self.earn())
        self.assertIsNone(self.earn())
        upgraded = NotificationService.badge_earned(
            self.player, badge_key="sessions", name="Committed", tier="gold", icon="mdi:calendar-check",
        )
        self.assertIsNotNone(upgraded)
        self.assertEqual(Notification.objects.filter(type="badge_earned").count(), 2)
        self.assertEqual(
            Notification.objects.get(data__tier="gold").dedup_key,
            f"badge_earned:{self.player.id}:sessions:gold",
        )

    def test_evaluate_notifies_after_commit_and_only_then(self):
        self.quick_session()
        with self.captureOnCommitCallbacks(execute=True):
            BadgeService.evaluate(self.player)
        notification = Notification.objects.get(type="badge_earned")
        self.assertEqual(notification.data["badge_key"], "first_session")
        self.assertEqual(notification.data["tier"], "bronze")

    def test_notify_off_sends_nothing(self):
        self.quick_session()
        with self.captureOnCommitCallbacks(execute=True):
            BadgeService.evaluate(self.player, notify=False)
        self.assertFalse(Notification.objects.filter(type="badge_earned").exists())
