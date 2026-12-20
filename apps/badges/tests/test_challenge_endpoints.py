"""GET /badges/challenges[/<slug>], the training home's card, /badges/me's rule, seed, purge."""

import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command as PurgeCommand
from apps.accounts.models import User
from apps.badges import counters
from apps.badges.models import Badge, Challenge, ChallengeEntry
from apps.badges.services.badge_service import BadgeService
from apps.badges.tests.challenges_base import CHALLENGES, ChallengesTestBase, challenge_url
from apps.squads.tests.base import make_user
from utils.validations import validate_username_format

UTC = datetime.timezone.utc
VIEW_KEYS = {
    "id", "slug", "name", "description", "icon", "starts_on", "ends_on", "days_left",
    "starts_in_days", "target", "unit", "unit_singular", "participants", "joined",
    "joined_at", "value", "completed_at", "badge",
}


class ChallengeListTests(ChallengesTestBase):

    def test_active_upcoming_and_past(self):
        self.make_challenge("second", order=1, start=-3)
        self.make_challenge("first", order=0, start=-1)
        self.make_challenge("first-earlier", order=0, start=-2)
        self.make_challenge("soon", start=10, end=20)
        self.make_challenge("too-far", start=31, end=40)
        self.make_challenge("in-thirty", start=30, end=40)
        past_joined = self.make_challenge("past-joined", start=-20, end=-10)
        self.make_challenge("past-not-joined", start=-20, end=-10)
        self.make_challenge("draft", published=False)
        self.make_challenge("cricket", sports=[self.cricket])
        self.enter(past_joined)

        data = self.challenges()
        self.assertEqual(self.slugs(data["active"]), ["first-earlier", "first", "second"])
        self.assertEqual(self.slugs(data["upcoming"]), ["soon", "in-thirty"])
        self.assertEqual(self.slugs(data["past"]), ["past-joined"])

    def test_past_is_newest_first_and_at_most_twenty(self):
        for index in range(22):
            challenge = self.make_challenge(f"old-{index}", start=-60 + index, end=-40 + index)
            self.enter(challenge, completed_at=timezone.now(), value_at_completion=3)
        past = self.challenges()["past"]
        self.assertEqual(len(past), 20)
        self.assertEqual(past[0]["slug"], "old-21")
        self.assertEqual(past[-1]["slug"], "old-2")

    def test_the_view(self):
        challenge = self.make_challenge(start=-5, end=4, target=12)
        view = self.challenges()["active"][0]
        self.assertEqual(set(view), VIEW_KEYS)
        self.assertEqual(view["id"], str(challenge.id))
        self.assertEqual(view["starts_on"], self.day(-5).isoformat())
        self.assertEqual(view["ends_on"], self.day(4).isoformat())
        self.assertEqual(view["days_left"], 4)
        self.assertIsNone(view["starts_in_days"])
        self.assertEqual((view["target"], view["unit"], view["unit_singular"]),
                         (12, "sessions", "session"))
        self.assertEqual((view["joined"], view["joined_at"], view["value"], view["completed_at"]),
                         (False, None, None, None))
        self.assertEqual(view["badge"], {
            "key": "challenge_kickoff", "name": "Kickoff",
            "icon": "mdi:rocket-launch-outline", "tier": "gold",
        })

    def test_days_left_is_zero_on_the_last_day_and_starts_in_days_before(self):
        self.make_challenge("last-day", start=-3, end=0)
        self.make_challenge("tomorrow", start=1, end=5)
        data = self.challenges()
        self.assertEqual(data["active"][0]["days_left"], 0)
        self.assertEqual(data["upcoming"][0]["starts_in_days"], 1)
        self.assertIsNone(data["upcoming"][0]["days_left"])

    def test_participants_and_values(self):
        live = self.make_challenge("live", target=5)
        soon = self.make_challenge("soon", start=3, end=9)
        done = self.make_challenge("done", start=-20, end=-10, target=2)
        missed = self.make_challenge("missed", start=-20, end=-10, target=9)
        for name in ("ravi", "meera"):
            self.enter(live, user=self.make_player(name))
        self.enter(live)
        self.enter(soon)
        self.enter(done, completed_at=timezone.now(), value_at_completion=2)
        self.enter(missed)
        self.sessions_on(-15, -14, -13, -1, 0)

        data = self.challenges()
        active = data["active"][0]
        self.assertEqual((active["participants"], active["joined"], active["value"]), (3, True, 2))
        self.assertEqual(data["upcoming"][0]["value"], 0)
        past = {view["slug"]: view for view in data["past"]}
        self.assertEqual(past["done"]["value"], 2)      # frozen at completion
        self.assertEqual(past["missed"]["value"], 3)    # over the whole window
        self.assertIsNotNone(past["done"]["completed_at"])
        self.assertIsNone(past["missed"]["completed_at"])

    def test_the_players_today_in_their_time_zone_late_night_ist(self):
        january = self.make_challenge("january", sync=True)
        january.starts_on, january.ends_on = datetime.date(2027, 1, 1), datetime.date(2027, 1, 31)
        january.save()
        february = self.make_challenge("february")
        february.starts_on, february.ends_on = datetime.date(2027, 2, 1), datetime.date(2027, 2, 28)
        february.save()

        india = self.player
        self.settings_for(india, timezone="Asia/Kolkata")
        utc = self.make_player("ravi")
        self.settings_for(utc, timezone="UTC")
        self.enter(january, user=india)
        self.enter(january, user=utc)

        # 31 Jan 19:00 UTC is 1 Feb 00:30 in India.
        moment = datetime.datetime(2027, 1, 31, 19, 0, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=moment):
            self.auth(india)
            ist = self.challenges()
            self.auth(utc)
            plain = self.challenges()

        self.assertEqual(self.slugs(ist["active"]), ["february"])
        self.assertEqual(ist["active"][0]["days_left"], 27)
        self.assertEqual(self.slugs(ist["upcoming"]), [])
        self.assertEqual(self.slugs(ist["past"]), ["january"])

        self.assertEqual(self.slugs(plain["active"]), ["january"])
        self.assertEqual(plain["active"][0]["days_left"], 0)
        self.assertEqual(self.slugs(plain["upcoming"]), ["february"])
        self.assertEqual(plain["upcoming"][0]["starts_in_days"], 1)
        self.assertEqual(self.slugs(plain["past"]), [])

    def test_a_query_ceiling_for_the_list(self):
        self.make_challenge("a1")
        self.make_challenge("a2")
        self.make_challenge("u1", start=3, end=9)
        old = self.make_challenge("p1", start=-20, end=-10)
        self.enter(old, completed_at=timezone.now(), value_at_completion=3)

        def count():
            with CaptureQueriesContext(connection) as queries:
                self.challenges()
            return len(queries.captured_queries)

        base = count()
        for index in range(3):
            self.make_challenge(f"more-a{index}")
            self.make_challenge(f"more-u{index}", start=4, end=9)
            past = self.make_challenge(f"more-p{index}", start=-30, end=-21)
            self.enter(past, completed_at=timezone.now(), value_at_completion=3)
        self.assertEqual(count(), base)

        self.enter(Challenge.objects.get(slug="a1"))
        self.enter(Challenge.objects.get(slug="a2"))
        self.assertEqual(count(), base + 2)  # one windowed value per joined active challenge
        self.assertLessEqual(base, 15)

    def test_coaches_and_org_actors_are_refused(self):
        coach = make_user("coach_l", role=User.Role.COACH)
        self.auth(coach)
        self.assert_error(self.client.get(CHALLENGES), 403, "players_only")
        org, _ = self.make_org(self.player)
        self.auth(self.player, org=org)
        self.assert_error(self.client.get(CHALLENGES), 403, "switch_to_personal")


class ChallengeDetailTests(ChallengesTestBase):

    def test_a_live_upcoming_or_far_one_reads(self):
        self.make_challenge("live")
        self.make_challenge("far", start=60, end=70)
        self.assertEqual(self.challenge("live")["slug"], "live")
        far = self.challenge("far")
        self.assertEqual(far["starts_in_days"], 60)

    def test_the_not_found_rules(self):
        self.make_challenge("draft", published=False)
        self.make_challenge("cricket", sports=[self.cricket])
        self.make_challenge("ended", start=-10, end=-1)
        joined_draft = self.make_challenge("joined-draft", published=False)
        self.enter(joined_draft)
        for slug in ("draft", "cricket", "ended", "joined-draft", "nope"):
            self.assert_error(self.client.get(challenge_url(slug)), 404, "not_found")

    def test_a_past_one_they_joined_stays_readable(self):
        ended = self.make_challenge("ended", start=-10, end=-1, target=1)
        self.enter(ended, completed_at=timezone.now(), value_at_completion=1)
        view = self.challenge("ended")
        self.assertTrue(view["joined"])
        self.assertIsNone(view["days_left"])
        self.assertIsNone(view["starts_in_days"])
        self.assertEqual(view["value"], 1)


class HomeChallengeTests(ChallengesTestBase):

    def home(self):
        response = self.client.get("/training/home")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]["challenge"]

    def test_the_priority(self):
        self.assertIsNone(self.home())
        self.make_challenge("soon", start=2, end=9)
        self.assertIsNone(self.home())  # upcoming is never the card

        self.make_challenge("promo", order=0)
        card = self.home()
        self.assertEqual((card["slug"], card["joined"], card["value"]), ("promo", False, None))

        done = self.make_challenge("done", order=1, target=1)
        self.enter(done, completed_at=timezone.now(), value_at_completion=1)
        self.assertEqual(self.home()["slug"], "done")

        live = self.make_challenge("open", order=2, target=5)
        self.enter(live)
        self.sessions_on(0)
        card = self.home()
        self.assertEqual((card["slug"], card["joined"], card["value"]), ("open", True, 1))
        self.assertIsNone(card["completed_at"])
        self.assertEqual(set(card), VIEW_KEYS)

    def test_a_promo_is_one_for_their_sports(self):
        self.make_challenge("cricket", sports=[self.cricket])
        self.make_challenge("draft", published=False)
        self.assertIsNone(self.home())

    def test_a_failure_never_breaks_the_home(self):
        self.make_challenge()
        with patch("apps.badges.selectors.challenge_selectors.home_challenge",
                   side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.badges.selectors.challenge_selectors", "ERROR"):
                self.assertIsNone(self.home())


class MyBadgesChallengeAreaTests(ChallengesTestBase):

    def keys(self, data):
        return [badge["key"] for badge in data["badges"]]

    def test_challenge_badges_are_listed_only_by_the_rule(self):
        self.make_challenge("live")
        self.make_challenge("soon", start=10, end=20)
        self.make_challenge("far", start=31, end=40)
        self.make_challenge("ended", start=-10, end=-1)
        self.make_challenge("draft", published=False)
        self.make_challenge("cricket", sports=[self.cricket])
        earned = self.make_challenge("ended-earned", start=-10, end=-1)
        self.enter(earned, completed_at=timezone.now(), value_at_completion=3)
        BadgeService.evaluate(self.player, counters=["challenge_completed"], notify=False)

        data = self.me()
        challenge_keys = [key for key in self.keys(data) if key.startswith("challenge_")]
        self.assertEqual(sorted(challenge_keys),
                         ["challenge_ended-earned", "challenge_live", "challenge_soon"])
        self.assertEqual(data["areas"], [{"key": "training", "label": "Training"},
                                         {"key": "matches", "label": "Matches"},
                                         {"key": "challenges", "label": "Challenges"}])
        earned_view = self.view_of(data, "challenge_ended-earned")
        self.assertEqual((earned_view["tier"], earned_view["area"], earned_view["value"]),
                         ("gold", "challenges", 1))
        live_view = self.view_of(data, "challenge_live")
        self.assertEqual((live_view["tier"], live_view["value"], live_view["next"]),
                         (None, 0, {"tier": "gold", "threshold": 1}))
        # training, matches, then challenges (the order of AREAS)
        areas = [badge["area"] for badge in data["badges"]]
        self.assertEqual(areas, sorted(areas, key=list(counters.AREAS).index))
        self.assertEqual(data["total"], len(data["badges"]))

    def test_the_area_is_left_out_when_it_has_nothing_to_show(self):
        self.make_challenge("ended", start=-10, end=-1)
        self.make_challenge("far", start=45, end=50)
        data = self.me()
        self.assertEqual(data["areas"], [{"key": "training", "label": "Training"},
                                         {"key": "matches", "label": "Matches"}])
        self.assertFalse(any(key.startswith("challenge_") for key in self.keys(data)))

    def test_every_challenge_badge_is_valued_in_one_batch(self):
        for index in range(4):
            self.make_challenge(f"live-{index}")
        with patch.object(counters, "value", wraps=counters.value) as value:
            self.me()
        self.assertNotIn("challenge_completed", [call.args[1] for call in value.call_args_list])


class SeedPurgeReservedTests(ChallengesTestBase):

    def seed(self):
        out = StringIO()
        call_command("seed_challenges", stdout=out)
        return out.getvalue()

    def test_the_seed_is_idempotent_and_makes_the_badge(self):
        self.assertIn("1 created, 0 updated, 0 unchanged", self.seed())
        self.assertIn("0 created, 0 updated, 1 unchanged", self.seed())
        challenge = Challenge.objects.get(slug="january-kickoff")
        self.assertEqual(challenge.name, "January Kickoff")
        self.assertEqual(challenge.description,
                         "Train 12 sessions in January. Every session counts, live or logged.")
        self.assertEqual((challenge.icon, challenge.counter, challenge.target),
                         ("mdi:rocket-launch-outline", "training_sessions", 12))
        self.assertEqual((challenge.unit, challenge.unit_singular), ("sessions", "session"))
        self.assertEqual((challenge.starts_on, challenge.ends_on),
                         (datetime.date(2027, 1, 1), datetime.date(2027, 1, 31)))
        self.assertTrue(challenge.is_published)
        self.assertEqual(challenge.order, 0)
        self.assertFalse(challenge.sports.exists())
        self.assertEqual(challenge.badge.key, "challenge_january-kickoff")
        self.assertEqual(Badge.objects.filter(counter="challenge_completed").count(), 1)

    def test_a_rerun_puts_the_fields_back_and_never_deletes(self):
        self.seed()
        Challenge.objects.filter(slug="january-kickoff").update(name="Renamed by hand", target=3)
        mine = self.make_challenge("mine")
        self.assertIn("0 created, 1 updated, 0 unchanged", self.seed())
        challenge = Challenge.objects.get(slug="january-kickoff")
        self.assertEqual((challenge.name, challenge.target), ("January Kickoff", 12))
        self.assertEqual(challenge.badge.name, "January Kickoff")
        self.assertTrue(Challenge.objects.filter(pk=mine.pk).exists())

    def test_the_purge_removes_their_entries_only(self):
        one = self.make_challenge("one", target=1)
        two = self.make_challenge("two", target=50)
        other = self.make_player("ravi")
        self.joined("one")
        self.joined("two")
        self.enter(one, user=other)
        self.sessions_on(0)
        self.client.post(challenge_url("one", "/join"))  # completes "one"

        counts = PurgeCommand()._purge(User.objects.get(pk=self.player.pk))

        self.assertEqual(counts["challenge_entries"], 2)
        self.assertFalse(ChallengeEntry.objects.filter(user=self.player).exists())
        self.assertTrue(ChallengeEntry.objects.filter(user=other, challenge=one).exists())
        self.assertTrue(Challenge.objects.filter(pk__in=[one.pk, two.pk]).count() == 2)
        self.assertTrue(Badge.objects.filter(pk__in=[one.badge_id, two.badge_id]).count() == 2)

    def test_challenges_is_a_reserved_handle(self):
        for handle in ("challenges", "Challenges"):
            with self.assertRaisesMessage(ValueError, "not allowed"):
                validate_username_format(handle)
