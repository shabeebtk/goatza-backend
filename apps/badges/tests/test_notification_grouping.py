"""
Badges earned together are ONE list row (notifications grouping, per run).

One evaluation run gives every badge_earned row it writes the same
``group_key`` (``badges:<user>:<run>``), so the list folds them into one row
("You earned 3 badges · …", ``data.badge_count``, the newest badge's icon).
Separate runs stay separate rows, one badge keeps the single line, and the
dedup key still decides whether a row is written at all.
"""

import datetime

from django.utils import timezone

from apps.badges.models import Badge
from apps.badges.services.badge_service import BadgeService
from apps.badges.tests.base import BadgesTestBase
from apps.notifications.models import Notification
from apps.notifications.services.notification_service import NotificationService

LIST = "/notifications/list"
MARK_READ = "/notifications/mark/read"


class BadgeGroupingTests(BadgesTestBase):

    def setUp(self):
        super().setUp()
        # Only this test's badges, so which ones move (and their words) is known.
        Badge.objects.update(is_active=False)
        # Ace: bronze at 1 session (silver far off). Bolt: bronze at 1, silver at 2.
        # Core: bronze at 1. Two sessions move all three: Ace bronze, Bolt silver,
        # Core bronze. (A badge name is 2–40 characters.)
        self.make_badge("a_badge", "training_sessions", {"bronze": 1, "silver": 50}, name="Ace", order=1)
        self.make_badge("b_badge", "training_sessions", {"bronze": 1, "silver": 2}, name="Bolt", order=2)
        self.make_badge("c_badge", "training_sessions", {"bronze": 1}, name="Core", order=3)
        for key, icon in (("a_badge", "mdi:alpha-a"), ("b_badge", "mdi:alpha-b"), ("c_badge", "mdi:alpha-c")):
            Badge.objects.filter(key=key).update(icon=icon)

    # ---- helpers ----

    def evaluate(self, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return BadgeService.evaluate(self.player, **kwargs)

    def badge_rows(self):
        return Notification.objects.filter(type="badge_earned", recipient_user=self.player)

    def order_newest_first(self, *keys):
        """Pin created_at so the newest is ``keys[0]`` (one run's rows are µs apart)."""
        base = timezone.now()
        for age, key in enumerate(keys):
            self.badge_rows().filter(data__badge_key=key).update(
                created_at=base - datetime.timedelta(seconds=age)
            )

    def listed_badge_rows(self):
        self.auth(self.player)
        response = self.client.get(LIST)
        self.assertEqual(response.status_code, 200, response.data)
        return [row for row in response.data["data"]["results"] if row["type"] == "badge_earned"]

    # ---- one run, several badges ----

    def test_one_evaluation_that_moves_three_badges_is_one_row(self):
        self.quick_session()
        self.quick_session()
        moved = self.evaluate()
        self.assertEqual({entry["key"] for entry in moved}, {"a_badge", "b_badge", "c_badge"})

        rows = list(self.badge_rows())
        self.assertEqual(len(rows), 3)
        keys = {row.group_key for row in rows}
        self.assertEqual(len(keys), 1)
        (key,) = keys
        self.assertTrue(key.startswith(f"badges:{self.player.id}:"), key)

        self.order_newest_first("a_badge", "b_badge", "c_badge")
        listed = self.listed_badge_rows()
        self.assertEqual(len(listed), 1)
        row = listed[0]
        self.assertEqual(row["text"], "You earned 3 badges · Ace · Bronze, Bolt · Silver and 1 more")
        self.assertEqual(row["data"]["badge_count"], 3)
        # The newest badge's data, icon included, is the row's.
        self.assertEqual(row["data"]["icon"], "mdi:alpha-a")
        self.assertEqual(row["data"]["badge_key"], "a_badge")
        self.assertEqual(row["url"], "/badges")

    def test_two_badges_name_both(self):
        Badge.objects.filter(key="c_badge").update(is_active=False)
        self.quick_session()
        self.quick_session()
        self.evaluate()
        self.order_newest_first("a_badge", "b_badge")

        listed = self.listed_badge_rows()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["text"], "You earned 2 badges · Ace · Bronze, Bolt · Silver")
        self.assertEqual(listed[0]["data"]["badge_count"], 2)

    def test_the_count_is_never_written_back_onto_the_row(self):
        self.quick_session()
        self.quick_session()
        self.evaluate()
        self.listed_badge_rows()
        for row in self.badge_rows():
            self.assertNotIn("badge_count", row.data)

    # ---- separate runs, one badge ----

    def test_two_separate_evaluations_are_two_rows(self):
        Badge.objects.filter(key__in=["b_badge", "c_badge"]).update(is_active=False)
        self.make_badge("d_badge", "training_sessions", {"bronze": 2}, name="Dash", order=4)

        self.quick_session()
        self.assertEqual([entry["key"] for entry in self.evaluate()], ["a_badge"])
        self.quick_session()
        self.assertEqual([entry["key"] for entry in self.evaluate()], ["d_badge"])

        rows = list(self.badge_rows())
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row.group_key for row in rows}), 2)

        listed = self.listed_badge_rows()
        self.assertEqual(
            sorted(row["text"] for row in listed),
            ["Badge earned · Ace · Bronze", "Badge earned · Dash · Bronze"],
        )
        self.assertEqual([row["data"]["badge_count"] for row in listed], [1, 1])

    def test_one_badge_keeps_the_single_line(self):
        Badge.objects.filter(key__in=["b_badge", "c_badge"]).update(is_active=False)
        self.quick_session()
        self.evaluate()

        listed = self.listed_badge_rows()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["text"], "Badge earned · Ace · Bronze")
        self.assertEqual(listed[0]["data"]["icon"], "mdi:alpha-a")

    # ---- dedup is unchanged ----

    def test_re_evaluating_the_same_tier_creates_nothing(self):
        self.quick_session()
        self.quick_session()
        self.evaluate()
        self.assertEqual(self.badge_rows().count(), 3)

        self.assertEqual(self.evaluate(), [])
        self.assertEqual(self.badge_rows().count(), 3)

        # Another run's group key does not get past the dedup key either.
        again = NotificationService.badge_earned(
            self.player, badge_key="a_badge", name="Ace", tier="bronze", icon="mdi:alpha-a",
            group_key=f"badges:{self.player.id}:another-run",
        )
        self.assertIsNone(again)
        self.assertEqual(self.badge_rows().count(), 3)

    def test_a_caller_without_a_group_key_still_gets_a_lone_row(self):
        notification = NotificationService.badge_earned(
            self.player, badge_key="a_badge", name="Ace", tier="bronze", icon="mdi:alpha-a",
        )
        self.assertEqual(notification.group_key, "")

    # ---- the grouped row behaves like the other grouped types ----

    def test_the_grouped_row_opens_badges_and_is_marked_read_together(self):
        self.quick_session()
        self.quick_session()
        self.evaluate()
        listed = self.listed_badge_rows()
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]["is_read"])
        self.assertEqual(listed[0]["url"], "/badges")

        response = self.client.post(f"{MARK_READ}?notification_id={listed[0]['id']}")
        self.assertEqual(response.status_code, 200, response.data)

        self.assertFalse(self.badge_rows().filter(is_read=False).exists())
        self.assertTrue(self.listed_badge_rows()[0]["is_read"])
