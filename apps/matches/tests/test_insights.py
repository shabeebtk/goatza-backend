"""
Advanced match stats — GET /matches/insights (Pro, ``person.match_stats``).

One fixture with numbers worked out by hand, so every figure the endpoint
returns is checked against arithmetic rather than against itself:

SEASON S (last year), football, played:
  m1  S-03-10  win   90'  rating 4  league    Alpha  goals 2, assists 1, dist 8.5
  m2  S-03-20  draw  45'  rating 3  league    Beta   goals 1,            dist 5.25
  m3  S-05-05  loss  --   --        friendly  Gamma  goals 3, assists 2
  (deleted)   S-05-06  win  goals 10        — never counts
  (cricket)   S-04-01  win  60'  wickets 3  — another sport
PREVIOUS SEASON P (the year before):
  p1  P-06-01  win   90'  goals 1
  p2  P-07-01  loss  90'  goals 0
and a scheduled fixture ahead, which never counts.

S: 3 matches, 135 known minutes over 2 matches, rating 3.5.
  goals    total 6   per match 2.00  per 90 (2+1)×90/135 = 2.00  best 3 (m3)
  assists  total 3   per match 1.00  per 90 1×90/135     = 0.67  best 2 (m3)
  conceded total 0   per match 0.00  per 90 0.00                 best —
  distance total 13.75 per match 4.58 (decimal: no per 90)        best 8.5 (m1)
P: 2 matches, goals per match 0.50.
"""

from datetime import date, timedelta

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from apps.billing.tests.base import PlansMixin
from apps.matches.models import MatchDiarySettings, MatchEntry
from apps.matches.selectors.insights_selectors import insights
from apps.matches.tests.base import MatchDiaryTestCase
from apps.sports.models import UserSport

INSIGHTS_URL = "/matches/insights"


class InsightsTestCase(PlansMixin, MatchDiaryTestCase):

    def setUp(self):
        super().setUp()
        self.S = self.today.year - 1
        self.P = self.today.year - 2
        UserSport.objects.create(
            user=self.player, sport=self.football, is_primary=True
        )
        UserSport.objects.create(user=self.player, sport=self.cricket)

        self.m1 = self._played(
            date=date(self.S, 3, 10), result="win", minutes_played=90,
            self_rating=4, match_type="league", opponent_name="Alpha",
            stats=[
                {"stat_field": self.goals.id, "value": 2},
                {"stat_field": self.assists.id, "value": 1},
                {"stat_field": self.distance.id, "value": "8.5"},
            ],
        )
        self.m2 = self._played(
            date=date(self.S, 3, 20), result="draw", minutes_played=45,
            self_rating=3, match_type="league", opponent_name="Beta",
            stats=[
                {"stat_field": self.goals.id, "value": 1},
                {"stat_field": self.distance.id, "value": "5.25"},
            ],
        )
        self.m3 = self._played(
            date=date(self.S, 5, 5), result="loss", minutes_played=None,
            match_type="friendly", opponent_name="Gamma",
            stats=[
                {"stat_field": self.goals.id, "value": 3},
                {"stat_field": self.assists.id, "value": 2},
            ],
        )
        deleted = self._played(
            date=date(self.S, 5, 6), result="win",
            stats=[{"stat_field": self.goals.id, "value": 10}],
        )
        MatchEntry.objects.filter(id=deleted.id).update(is_deleted=True)
        self.cricket_match = self._played(
            sport=self.cricket.id, date=date(self.S, 4, 1), result="win",
            minutes_played=60,
            stats=[{"stat_field": self.wickets.id, "value": 3}],
        )
        self._played(
            date=date(self.P, 6, 1), result="win", minutes_played=90,
            stats=[{"stat_field": self.goals.id, "value": 1}],
        )
        self._played(
            date=date(self.P, 7, 1), result="loss", minutes_played=90,
            stats=[{"stat_field": self.goals.id, "value": 0}],
        )
        self._fixture()

    def get(self, user=None, org=None, **params):
        headers = self._auth(user or self.player, org)
        return self.client.get(INSIGHTS_URL, params, **headers)

    def data(self, **params):
        response = self.get(**params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["data"]

    def pro(self, user=None):
        self.go_live()
        self.grant(user or self.player, "player_pro")
        cache.clear()

    def by_label(self, data):
        return {row["short_label"]: row for row in data["per_stat"]}


class LockedTests(InsightsTestCase):

    def test_free_gets_the_count_only(self):
        self.go_live()
        data = self.data(season=self.S)
        self.assertEqual(
            data,
            {
                "locked": True,
                "sport_id": str(self.football.id),
                "season": self.S,
                "matches": 3,
            },
        )

    def test_every_season_is_counted_for_all(self):
        self.go_live()
        data = self.data(season="all")
        self.assertTrue(data["locked"])
        self.assertEqual(data["season"], "all")
        self.assertEqual(data["matches"], 5)
        self.assertEqual(set(data), {"locked", "sport_id", "season", "matches"})

    def test_plans_off_is_open(self):
        self.assertFalse(self.data(season="all")["locked"])


class UnlockedTests(InsightsTestCase):

    def setUp(self):
        super().setUp()
        self.pro()

    def test_the_season_totals(self):
        data = self.data(season=self.S)
        self.assertFalse(data["locked"])
        self.assertEqual(data["sport_id"], str(self.football.id))
        self.assertEqual(data["season"], self.S)
        self.assertEqual(data["matches"], 3)
        self.assertEqual(data["minutes_total"], 135)
        self.assertEqual(data["matches_with_minutes"], 2)

    def test_per_stat_totals_per_match_per_90_and_best(self):
        data = self.data(season=self.S)
        rows = data["per_stat"]
        # The sport's ACTIVE fields, in their own order: the retired one is out.
        self.assertEqual(
            [row["short_label"] for row in rows], ["G", "A", "GC", "DIST"]
        )
        stats = self.by_label(data)

        goals = stats["G"]
        self.assertEqual(goals["field_id"], str(self.goals.id))
        self.assertEqual(goals["name"], "Goals")
        self.assertEqual(goals["value_type"], "integer")
        self.assertEqual(goals["total"], 6)
        self.assertEqual(goals["per_match"], 2.0)
        self.assertEqual(goals["per_90"], 2.0)
        self.assertEqual(
            goals["best"],
            {
                "value": 3,
                "match_id": str(self.m3.id),
                "date": date(self.S, 5, 5).isoformat(),
                "opponent_name": "Gamma",
            },
        )

        assists = stats["A"]
        self.assertEqual(assists["total"], 3)
        self.assertEqual(assists["per_match"], 1.0)
        self.assertEqual(assists["per_90"], 0.67)
        self.assertEqual(assists["best"]["match_id"], str(self.m3.id))

        conceded = stats["GC"]
        self.assertEqual(conceded["total"], 0)
        self.assertEqual(conceded["per_match"], 0.0)
        self.assertEqual(conceded["per_90"], 0.0)
        self.assertIsNone(conceded["best"])

        distance = stats["DIST"]
        self.assertEqual(distance["value_type"], "decimal")
        self.assertEqual(distance["unit"], "km")
        self.assertEqual(distance["total"], 13.75)
        self.assertEqual(distance["per_match"], 4.58)
        # Per 90 is for integer stats only.
        self.assertIsNone(distance["per_90"])
        self.assertEqual(distance["best"]["value"], 8.5)
        self.assertEqual(distance["best"]["match_id"], str(self.m1.id))
        self.assertEqual(distance["best"]["opponent_name"], "Alpha")

    def test_per_90_is_null_when_no_match_has_minutes(self):
        other = self.other
        UserSport.objects.create(user=other, sport=self.football, is_primary=True)
        self._played(
            actor=self.other_actor, date=date(self.S, 2, 2), minutes_played=None,
            stats=[{"stat_field": self.goals.id, "value": 2}],
        )
        self.pro(other)
        data = self.data(user=other, season=self.S)
        self.assertEqual(data["matches"], 1)
        self.assertEqual(data["matches_with_minutes"], 0)
        self.assertEqual(data["minutes_total"], 0)
        goals = self.by_label(data)["G"]
        self.assertEqual(goals["per_match"], 2.0)
        self.assertIsNone(goals["per_90"])

    def test_the_rating(self):
        rating = self.data(season=self.S)["rating"]
        self.assertEqual(rating["average"], 3.5)
        self.assertEqual(
            rating["trend"],
            [
                {"match_id": str(self.m1.id), "date": date(self.S, 3, 10).isoformat(), "rating": 4},
                {"match_id": str(self.m2.id), "date": date(self.S, 3, 20).isoformat(), "rating": 3},
            ],
        )

    def test_the_trend_is_the_last_ten_rated_oldest_first(self):
        start = date(self.S, 8, 1)
        made = [
            self._played(
                date=start + timedelta(days=i), self_rating=(i % 5) + 1,
            )
            for i in range(12)
        ]
        trend = self.data(season=self.S)["rating"]["trend"]
        self.assertEqual(len(trend), 10)
        self.assertEqual(
            [row["match_id"] for row in trend],
            [str(entry.id) for entry in made[2:]],
        )

    def test_by_month(self):
        self.assertEqual(
            self.data(season=self.S)["by_month"],
            [
                {"month": f"{self.S}-03", "matches": 2, "wins": 1, "draws": 1,
                 "losses": 0, "minutes": 135},
                {"month": f"{self.S}-05", "matches": 1, "wins": 0, "draws": 0,
                 "losses": 1, "minutes": 0},
            ],
        )

    def test_by_match_type(self):
        self.assertEqual(
            self.data(season=self.S)["by_match_type"],
            [
                {"match_type": "league", "label": "League", "matches": 2,
                 "wins": 1, "draws": 1, "losses": 0},
                {"match_type": "friendly", "label": "Friendly", "matches": 1,
                 "wins": 0, "draws": 0, "losses": 1},
            ],
        )

    def test_the_previous_season(self):
        previous = self.data(season=self.S)["previous"]
        self.assertEqual(previous["season"], self.P)
        self.assertEqual(previous["matches"], 2)
        per_match = {row["field_id"]: row["per_match"] for row in previous["per_stat"]}
        self.assertEqual(per_match[str(self.goals.id)], 0.5)
        self.assertEqual(per_match[str(self.assists.id)], 0.0)

    def test_no_previous_when_that_year_has_no_matches(self):
        self.assertIsNone(self.data(season=self.P)["previous"])

    def test_season_all(self):
        data = self.data(season="all")
        self.assertEqual(data["season"], "all")
        # m1, m2, m3, p1, p2 — not the deleted one, not the fixture.
        self.assertEqual(data["matches"], 5)
        self.assertIsNone(data["previous"])
        self.assertEqual(self.by_label(data)["G"]["total"], 7)

    def test_no_season_reads_as_all(self):
        self.assertEqual(self.data()["season"], "all")

    def test_a_bad_season_is_400(self):
        response = self.get(season="last")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_sport_filter(self):
        data = self.data(season=self.S, sport_id=str(self.cricket.id))
        self.assertEqual(data["sport_id"], str(self.cricket.id))
        self.assertEqual(data["matches"], 1)
        wickets = self.by_label(data)["W"]
        self.assertEqual(wickets["total"], 3)
        self.assertEqual(wickets["per_match"], 3.0)
        self.assertEqual(wickets["per_90"], 4.5)
        self.assertEqual(wickets["best"]["match_id"], str(self.cricket_match.id))

    def test_the_primary_sport_is_the_default(self):
        self.assertEqual(self.data(season=self.S)["sport_id"], str(self.football.id))

    def test_no_primary_sport_and_no_sport_id(self):
        UserSport.objects.filter(user=self.player).delete()
        data = self.data(season=self.S)
        self.assertIsNone(data["sport_id"])
        self.assertEqual(data["per_stat"], [])
        # Every sport's played matches, the cricket one included.
        self.assertEqual(data["matches"], 4)

    def test_a_bad_sport_id_is_400(self):
        response = self.get(sport_id="nope")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OwnerOnlyTests(InsightsTestCase):

    def test_another_player_reads_only_their_own(self):
        self.pro(self.other)
        data = self.data(user=self.other, season="all")
        self.assertEqual(data["matches"], 0)
        self.assertEqual(data["by_month"], [])

    def test_a_coach_and_an_org_actor_are_refused(self):
        self.pro()
        response = self.get(user=self.coach)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.get(user=self.orguser, org=self.org)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class QueryCeilingTests(InsightsTestCase):

    def test_the_selector_is_at_most_fifteen_queries(self):
        with CaptureQueriesContext(connection) as queries:
            insights(self.player, None, self.S)
        self.assertLessEqual(len(queries), 15, [q["sql"] for q in queries])

    def test_the_endpoint_with_a_warm_cache(self):
        self.pro()
        self.data(season=self.S)  # warms the entitlement cache
        with CaptureQueriesContext(connection) as queries:
            self.data(season=self.S)
        self.assertLessEqual(len(queries), 17, [q["sql"] for q in queries])


class ShowcaseUnchangedTests(InsightsTestCase):

    def test_the_showcase_summary_keeps_its_shape(self):
        self.pro()
        MatchDiarySettings.objects.filter(user=self.player).update(
            showcase_summary=True
        )
        headers = self._auth(self.other)
        response = self.client.get(
            f"/matches/summary/{self.player.username}", **headers
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            set(response.data["data"]),
            {
                "total_matches", "wins", "losses", "draws", "minutes_total",
                "average_rating", "form", "stats", "username",
                "current_streak_weeks", "longest_streak_weeks", "is_owner",
                "clean_sheets", "hat_tricks", "captain_count",
                "player_of_match_count", "goals_for", "goals_against",
                "scored_matches", "current_season",
            },
        )
        for key in ("per_stat", "by_month", "previous", "locked"):
            self.assertNotIn(key, response.data["data"])
