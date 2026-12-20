"""
"How did it go vs City FC?": once per fixture, two hours after it should have
kicked off, in the timezone it was logged in.
"""

import datetime
from io import StringIO

from django.core.management import call_command

from apps.accounts.models import User
from apps.matches.models import MatchEntry
from apps.matches.services.reminder_jobs import send_result_reminders
from apps.matches.tests.base import MatchDiaryTestCase
from apps.notifications.models import Notification
from apps.notifications.services.deeplink_service import build_notification_url

UTC = datetime.timezone.utc


class ResultReminderTests(MatchDiaryTestCase):

    def setUp(self):
        super().setUp()
        # 16:00 kick-off in Kolkata is 10:30 UTC, so the reminder is due 12:30.
        self.day = self.today
        self.due = datetime.datetime.combine(
            self.day, datetime.time(12, 30), tzinfo=UTC
        )
        self.before = self.due - datetime.timedelta(minutes=1)

    def fixture(self, **overrides):
        return self._fixture(**{
            "date": self.day, "kickoff_time": datetime.time(16, 0),
            "opponent_name": "City FC", **overrides,
        })

    def send(self, now=None):
        with self.captureOnCommitCallbacks(execute=True):
            return send_result_reminders(now or self.due)

    def sent(self):
        return Notification.objects.filter(
            type=Notification.Type.MATCH_RESULT_REMINDER
        )

    def test_two_hours_after_kick_off_and_only_once(self):
        fixture = self.fixture()

        self.assertEqual(self.send(self.before)["sent"], 0)
        self.assertEqual(self.send()["sent"], 1)
        self.assertEqual(self.send()["sent"], 0)

        notification = self.sent().get()
        self.assertEqual(notification.recipient_user, self.player)
        self.assertEqual(notification.data, {
            "match_id": str(fixture.id),
            "opponent_name": "City FC",
            "date": self.day.isoformat(),
        })
        self.assertEqual(
            build_notification_url(notification), f"/matches?log={fixture.id}"
        )

    def test_the_entrys_own_timezone(self):
        # 16:00 in Dubai is 12:00 UTC: due at 14:00, not 12:30.
        self.fixture(timezone="Asia/Dubai")

        self.assertEqual(self.send()["sent"], 0)
        self.assertEqual(
            self.send(self.due + datetime.timedelta(minutes=90))["sent"], 1
        )

    def test_no_kick_off_means_six_in_the_evening(self):
        self.fixture(kickoff_time=None)  # 18:00 IST is 12:30 UTC, due 14:30

        self.assertEqual(self.send()["sent"], 0)
        self.assertEqual(
            self.send(self.due + datetime.timedelta(hours=2))["sent"], 1
        )

    def test_played_deleted_and_old_fixtures_are_left_alone(self):
        self._played(opponent_name="Done FC")
        MatchEntry.objects.filter(pk=self.fixture().pk).update(is_deleted=True)
        self.fixture(date=self.day - datetime.timedelta(days=4))

        self.assertEqual(self.send()["sent"], 0)

        self.fixture(date=self.day - datetime.timedelta(days=3))
        self.assertEqual(self.send()["sent"], 1)

    def test_only_players_who_can_be_told(self):
        self.fixture()
        User.objects.filter(pk=self.player.pk).update(is_active=False)

        self.assertEqual(self.send()["sent"], 0)

    def test_moving_it_to_a_later_day_earns_another(self):
        fixture = self.fixture()
        self.send()
        later = self.day + datetime.timedelta(days=7)

        self._update(fixture.id, {"date": later.isoformat()})

        self.assertEqual(
            self.send(self.due + datetime.timedelta(days=7))["sent"], 1
        )

    def test_the_command_says_what_it_did(self):
        out = StringIO()
        call_command("send_match_result_reminders", stdout=out)
        self.assertIn("sent 0", out.getvalue())
