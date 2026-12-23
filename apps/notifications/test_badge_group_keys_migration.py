"""
notifications 0025: badge_earned rows written before per-run grouping get a
group_key inferred from time.

Per player, oldest first, a row within 60 s of the PREVIOUS row joins its group
(``badges:<user>:<first row id>``); a longer gap starts a new one. Only blank
keys are touched, so a second run changes nothing.
"""

import datetime
import importlib

from django.apps import apps as django_apps
from django.test import TestCase
from django.utils import timezone

from apps.notifications.models import Notification
from apps.squads.tests.base import make_user

migration = importlib.import_module("apps.notifications.migrations.0025_badge_earned_group_keys")


class BadgeGroupKeysMigrationTests(TestCase):

    def setUp(self):
        self.asha = make_user("asha")
        self.ravi = make_user("ravi")
        self.start = timezone.now() - datetime.timedelta(days=3)
        self.seq = 0

    def badge_row(self, user, seconds, *, group_key="", type="badge_earned"):
        """A row created ``seconds`` after self.start (created_at is auto_now_add)."""
        self.seq += 1
        row = Notification.objects.create(
            type=type,
            recipient_user=user,
            data={"badge_key": f"b{self.seq}", "name": f"B{self.seq}", "tier": "bronze"},
            dedup_key=f"test:{self.seq}",
            group_key=group_key,
        )
        Notification.objects.filter(id=row.id).update(
            created_at=self.start + datetime.timedelta(seconds=seconds)
        )
        return row

    def run_migration(self):
        migration.group_old_badge_rows(django_apps, None)

    def key_of(self, row):
        return Notification.objects.get(id=row.id).group_key

    def test_rows_10_seconds_apart_share_a_key_named_by_the_first(self):
        first = self.badge_row(self.asha, 0)
        second = self.badge_row(self.asha, 10)
        self.run_migration()
        self.assertEqual(self.key_of(first), f"badges:{self.asha.id}:{first.id}")
        self.assertEqual(self.key_of(second), self.key_of(first))

    def test_rows_5_minutes_apart_do_not(self):
        first = self.badge_row(self.asha, 0)
        later = self.badge_row(self.asha, 300)
        self.run_migration()
        self.assertEqual(self.key_of(first), f"badges:{self.asha.id}:{first.id}")
        self.assertEqual(self.key_of(later), f"badges:{self.asha.id}:{later.id}")

    def test_the_gap_is_to_the_previous_row_not_the_first(self):
        # 0 → 50 → 100: each within 60 s of the one before, so ONE burst.
        rows = [self.badge_row(self.asha, s) for s in (0, 50, 100)]
        self.run_migration()
        self.assertEqual({self.key_of(row) for row in rows}, {f"badges:{self.asha.id}:{rows[0].id}"})

    def test_exactly_60_seconds_still_joins_and_61_does_not(self):
        a = self.badge_row(self.asha, 0)
        b = self.badge_row(self.asha, 60)
        c = self.badge_row(self.asha, 121)
        self.run_migration()
        self.assertEqual(self.key_of(b), self.key_of(a))
        self.assertNotEqual(self.key_of(c), self.key_of(b))

    def test_two_players_never_share_a_key(self):
        mine = self.badge_row(self.asha, 0)
        theirs = self.badge_row(self.ravi, 1)
        self.run_migration()
        self.assertEqual(self.key_of(mine), f"badges:{self.asha.id}:{mine.id}")
        self.assertEqual(self.key_of(theirs), f"badges:{self.ravi.id}:{theirs.id}")

    def test_a_row_that_has_a_key_is_untouched(self):
        keyed = self.badge_row(self.asha, 0, group_key="badges:x:run")
        blank = self.badge_row(self.asha, 5)
        self.run_migration()
        self.assertEqual(self.key_of(keyed), "badges:x:run")
        # A keyed row is not part of the chain: the blank one starts its own.
        self.assertEqual(self.key_of(blank), f"badges:{self.asha.id}:{blank.id}")

    def test_other_types_are_untouched(self):
        other = self.badge_row(self.asha, 0, type="training_reminder")
        self.run_migration()
        self.assertEqual(self.key_of(other), "")

    def test_a_second_run_changes_nothing(self):
        rows = [self.badge_row(self.asha, s) for s in (0, 10, 400)]
        self.run_migration()
        before = {row.id: self.key_of(row) for row in rows}
        self.run_migration()
        self.assertEqual({row.id: self.key_of(row) for row in rows}, before)

    def test_more_rows_than_one_batch(self):
        # Past BATCH_SIZE, so the flush inside the loop and the one after it both run.
        count = migration.BATCH_SIZE + 3
        Notification.objects.bulk_create([
            Notification(
                type="badge_earned", recipient_user=self.asha,
                data={"badge_key": f"bulk{n}"}, dedup_key=f"bulk:{n}",
            )
            for n in range(count)
        ])
        self.run_migration()
        rows = Notification.objects.filter(type="badge_earned", recipient_user=self.asha)
        self.assertFalse(rows.filter(group_key="").exists())
        # Written within the same second: one burst, one key.
        self.assertEqual(rows.values("group_key").distinct().count(), 1)
