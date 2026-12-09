import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command
from apps.accounts.models import User
from apps.moderation.models import Block
from apps.notifications.models import Notification
from apps.notifications.services.deeplink_service import build_notification_url
from apps.notifications.services.grouping_service import NotificationGroupingService
from apps.notifications.services.notification_service import (
    build_notification_payload,
    streak_at_risk_copy,
    training_reminder_copy,
)
from apps.squads.tests.base import make_user
from apps.streaks.models import ActivityStreak
from apps.training.models import (
    Exercise,
    PersonalBest,
    TrainingRoutine,
    TrainingSession,
    TrainingSettings,
)
from apps.training.services.reminder_jobs import send_due_reminders, send_streak_nudges
from apps.training.tests.base import BASE, TrainingTestBase

UTC = datetime.timezone.utc


class SummaryTests(TrainingTestBase):

    def url(self, username="asha"):
        return f"{BASE}/summary/{username}"

    def test_the_owner_previews_with_the_toggle_off(self):
        self.logged([(self.squats, [{"reps": 10}])])
        data = self.client.get(self.url()).data["data"]
        self.assertTrue(data["is_owner"])
        self.assertFalse(data["shown"])
        self.assertEqual(data["total_sessions"], 1)
        self.assertEqual(data["since"], self.today.isoformat())

    def test_every_refusal_is_the_same_404(self):
        viewer = self.make_player("ben")
        coach = make_user("coach_c", role=User.Role.COACH)
        self.auth(viewer)
        self.assert_error(self.client.get(self.url()), 404, "not_found")      # toggle off / no row
        self.settings_for(show_on_profile=True)
        self.assertEqual(self.client.get(self.url()).status_code, 200)

        self.assert_error(self.client.get(self.url("nobody_here")), 404, "not_found")
        self.assert_error(self.client.get(self.url("coach_c")), 404, "not_found")  # not a player

        block = Block.objects.create(blocker_user=self.player, blocked_user=viewer)
        self.assert_error(self.client.get(self.url()), 404, "not_found")  # either way
        block.delete()
        Block.objects.create(blocker_user=viewer, blocked_user=self.player)
        self.assert_error(self.client.get(self.url()), 404, "not_found")

        User.objects.filter(pk=self.player.pk).update(deletion_requested_at=timezone.now())
        self.auth(coach)
        self.assert_error(self.client.get(self.url()), 404, "not_found")

    def test_any_signed_in_actor_reads_a_shown_line(self):
        self.settings_for(show_on_profile=True)
        coach = make_user("coach_d", role=User.Role.COACH)
        org, _ = self.make_org(coach)
        self.auth(coach, org=org)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["data"]["is_owner"])

    def test_per_week_counts_the_last_four_complete_weeks(self):
        monday = self.today - datetime.timedelta(days=self.today.weekday())
        for days_back in (1, 8, 9, 15, 22):  # four complete weeks before this one
            self.logged([(self.squats, [{"reps": 10}])],
                        local_date=monday - datetime.timedelta(days=days_back))
        self.logged([(self.squats, [{"reps": 10}])], local_date=monday)  # this week: not counted
        data = self.client.get(self.url()).data["data"]
        self.assertEqual(data["sessions_4w"], 5)
        self.assertEqual(data["per_week"], 1.2)
        self.assertEqual(data["total_sessions"], 6)


class NotificationCopyTests(TrainingTestBase):

    def test_reminder_copy(self):
        self.assertEqual(training_reminder_copy({"done": 1, "goal": 3, "streak_weeks": 0}),
                         ("Time to train", "1 of 3 sessions this week."))
        self.assertEqual(training_reminder_copy({"done": 3, "goal": 3, "streak_weeks": 4}),
                         ("Time to train", "Weekly goal done. Keep it going? 4-week streak."))

    def test_streak_copy(self):
        self.assertEqual(streak_at_risk_copy({"streak_weeks": 5}),
                         ("Keep your 5-week streak", "Train or log a match today. The week ends tonight."))

    def test_push_list_and_link_agree(self):
        notification = Notification.objects.create(
            type=Notification.Type.TRAINING_REMINDER, recipient_user=self.player,
            data={"done": 0, "goal": 3, "streak_weeks": 2},
        )
        title, body = training_reminder_copy(notification.data)
        payload = build_notification_payload(notification)
        self.assertEqual((payload["title"], payload["body"]), (title, body))
        self.assertEqual(
            NotificationGroupingService._build_text(
                notification.type, [], 0, data=notification.data
            ),
            f"{title} · {body}",
        )
        self.assertEqual(build_notification_url(notification), "/training")


class ReminderJobTests(TrainingTestBase):

    def setUp(self):
        super().setUp()
        self.now = datetime.datetime(2026, 12, 2, 12, 30, tzinfo=UTC)  # Wed 18:00 IST
        self.settings = self.settings_for(
            reminders_enabled=True, reminder_days=[0, 2, 4],
            reminder_time=datetime.time(18, 0), timezone="Asia/Kolkata",
        )
        TrainingSettings.objects.filter(pk=self.settings.pk).update(next_reminder_at=self.now)

    def reminders(self):
        return Notification.objects.filter(type=Notification.Type.TRAINING_REMINDER,
                                           recipient_user=self.player)

    def test_a_due_reminder_is_sent_once_and_moved_on(self):
        with patch("apps.notifications.services.notification_service._dispatch"):
            counts = send_due_reminders(self.now)
            again = send_due_reminders(self.now)
        self.assertEqual(counts["sent"], 1)
        self.assertEqual(again["due"], 0)
        self.assertEqual(self.reminders().count(), 1)
        self.assertEqual(self.reminders().get().data, {"done": 0, "goal": 3, "streak_weeks": 0})
        self.assertEqual(  # Friday 18:00 IST
            TrainingSettings.objects.get(pk=self.settings.pk).next_reminder_at,
            datetime.datetime(2026, 12, 4, 12, 30, tzinfo=UTC),
        )

    def test_a_lost_claim_sends_nothing(self):
        TrainingSettings.objects.filter(pk=self.settings.pk).update(
            next_reminder_at=self.now - datetime.timedelta(minutes=1)
        )
        stale = TrainingSettings.objects.get(pk=self.settings.pk)
        # another run claims it first
        TrainingSettings.objects.filter(pk=stale.pk, next_reminder_at=stale.next_reminder_at).update(
            next_reminder_at=self.now + datetime.timedelta(days=2)
        )
        with patch("apps.notifications.services.notification_service._dispatch"):
            counts = send_due_reminders(self.now)
        self.assertEqual(counts["sent"], 0)
        self.assertFalse(self.reminders().exists())

    def test_trained_today_is_skipped_but_still_moved_on(self):
        TrainingSession.objects.create(
            user=self.player, client_id="00000000-0000-7000-8000-000000000001",
            name="x", started_at=self.now, ended_at=self.now, duration_seconds=0,
            local_date=datetime.date(2026, 12, 2), timezone="Asia/Kolkata",
        )
        with patch("apps.notifications.services.notification_service._dispatch"):
            counts = send_due_reminders(self.now)
        self.assertEqual(counts["trained_today"], 1)
        self.assertFalse(self.reminders().exists())
        self.assertGreater(TrainingSettings.objects.get(pk=self.settings.pk).next_reminder_at, self.now)

    def test_unreachable_players_are_never_told(self):
        for update in ({"is_active": False}, {"deletion_requested_at": self.now},
                       {"guardian_consent_status": User.GuardianConsentStatus.PENDING},
                       {"role": User.Role.COACH}):
            User.objects.filter(pk=self.player.pk).update(**update)
            with patch("apps.notifications.services.notification_service._dispatch"):
                self.assertEqual(send_due_reminders(self.now)["due"], 0, update)
            User.objects.filter(pk=self.player.pk).update(
                is_active=True, deletion_requested_at=None, role=User.Role.PLAYER,
                guardian_consent_status=User.GuardianConsentStatus.NOT_NEEDED,
            )

    def test_the_command_runs_the_job(self):
        out = StringIO()
        with patch("apps.notifications.services.notification_service._dispatch"):
            call_command("send_training_reminders", stdout=out)
        self.assertIn("Training reminders", out.getvalue())


class StreakNudgeTests(TrainingTestBase):

    def setUp(self):
        super().setUp()
        self.sunday_evening = datetime.datetime(2026, 12, 6, 12, 40, tzinfo=UTC)  # Sun 18:10 IST
        self.settings_for(streak_nudge=True, timezone="Asia/Kolkata")
        ActivityStreak.objects.create(
            user=self.player, current_weeks=3, longest_weeks=3, total_active_weeks=3,
            last_active_week=datetime.date(2026, 11, 23),  # last week's Monday
        )

    def nudges(self):
        return Notification.objects.filter(type=Notification.Type.STREAK_AT_RISK,
                                           recipient_user=self.player)

    def test_sunday_evening_with_nothing_this_week(self):
        with patch("apps.notifications.services.notification_service._dispatch"):
            self.assertEqual(send_streak_nudges(self.sunday_evening)["sent"], 1)
            self.assertEqual(send_streak_nudges(self.sunday_evening)["sent"], 0)  # one a week
        self.assertEqual(self.nudges().get().data, {"streak_weeks": 3})

    def test_not_another_hour_or_day(self):
        with patch("apps.notifications.services.notification_service._dispatch"):
            send_streak_nudges(self.sunday_evening - datetime.timedelta(hours=1))
            send_streak_nudges(self.sunday_evening - datetime.timedelta(days=1))
        self.assertFalse(self.nudges().exists())

    def test_not_when_active_this_week_off_or_short(self):
        ActivityStreak.objects.filter(user=self.player).update(last_active_week=datetime.date(2026, 11, 30))
        with patch("apps.notifications.services.notification_service._dispatch"):
            send_streak_nudges(self.sunday_evening)
        self.assertFalse(self.nudges().exists())

        ActivityStreak.objects.filter(user=self.player).update(
            last_active_week=datetime.date(2026, 11, 23), current_weeks=1
        )
        with patch("apps.notifications.services.notification_service._dispatch"):
            send_streak_nudges(self.sunday_evening)
        self.assertFalse(self.nudges().exists())

        ActivityStreak.objects.filter(user=self.player).update(current_weeks=3)
        TrainingSettings.objects.filter(user=self.player).update(streak_nudge=False)
        with patch("apps.notifications.services.notification_service._dispatch"):
            send_streak_nudges(self.sunday_evening)
        self.assertFalse(self.nudges().exists())


class PurgeTests(TrainingTestBase):

    def test_the_account_purge_hard_deletes_training(self):
        custom = Exercise(owner=self.player, name="Mine", category=self.strength,
                          measure="reps", is_published=False, default_reps=10)
        custom.save()
        response = self.client.post(f"{BASE}/routines", {"name": "My routine", "items": [
            {"exercise_id": str(custom.id)}]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.logged([(custom, [{"reps": 10}]), (self.squats, [{"reps": 10}])])
        self.logged([(self.squats, [{"reps": 12}])])
        self.settings_for()

        counts = Command()._purge(User.objects.get(pk=self.player.pk))

        self.assertEqual(counts["training_sessions"], 2)
        self.assertEqual(counts["training_routines"], 1)
        self.assertEqual(counts["training_exercises"], 1)
        self.assertEqual(counts["training_settings"], 1)
        self.assertEqual(counts["activity_streaks"], 1)
        self.assertGreaterEqual(counts["training_bests"], 2)
        for model, field in ((TrainingSession, "user"), (PersonalBest, "user"),
                             (TrainingRoutine, "owner"), (Exercise, "owner"),
                             (TrainingSettings, "user"), (ActivityStreak, "user")):
            self.assertFalse(model.objects.filter(**{field: self.player}).exists(), model)
        self.assertTrue(Exercise.objects.filter(pk=self.squats.pk).exists())  # the library stays
