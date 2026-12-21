"""
The season report, its CSV and the two share cards: the owner's, and the first
two behind ``person.match_report``.
"""

import csv
import io
from datetime import date

from rest_framework import status

from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.matches.models import MatchEntry
from apps.matches.tests.base import MatchDiaryTestCase

REPORT_URL = "/matches/report"
EXPORT_URL = "/matches/export.csv"
SEASON_CARD_URL = "/matches/card/season"


class ReportTestCase(PlansMixin, MatchDiaryTestCase):

    def setUp(self):
        super().setUp()
        self.S = self.today.year - 1
        self.first = self._played(
            date=date(self.S, 3, 10), team_score=4, opponent_score=0,
            minutes_played=90, self_rating=5, opponent_name="Alpha",
            team_name="School XI", position=self.keeper.id, is_captain=True,
            stats=[
                {"stat_field": self.goals.id, "value": 3},
                {"stat_field": self.assists.id, "value": 1},
            ],
        )
        self._played(
            date=date(self.S, 3, 20), team_score=1, opponent_score=1,
            minutes_played=45, self_rating=3, opponent_name="Beta",
            stats=[{"stat_field": self.goals.id, "value": 1}],
        )
        self._played(
            date=date(self.S, 5, 5), team_score=0, opponent_score=2,
            minutes_played=None, opponent_name="=HYPERLINK(1)",
        )
        self._played(date=self.today, opponent_name="This year")
        self._fixture()

    def get(self, url, user=None, org=None, **params):
        headers = self._auth(user or self.player, org)
        return self.client.get(url, params, **headers)

    def rows(self, **params):
        resp = self.get(EXPORT_URL, **params)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        text = resp.content.decode("utf-8")
        return resp, list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


class ReportTests(ReportTestCase):

    def test_the_season_added_up(self):
        data = self.get(REPORT_URL, season=self.S).data["data"]

        totals = data["totals"]
        self.assertEqual(
            (totals["matches"], totals["wins"], totals["draws"], totals["losses"]),
            (3, 1, 1, 1),
        )
        self.assertEqual((totals["goals"], totals["assists"]), (4, 1))
        self.assertEqual((totals["goals_for"], totals["goals_against"]), (5, 3))
        self.assertEqual(totals["average_rating"], 4.0)
        goals = next(row for row in data["stats"] if row["name"] == "Goals")
        self.assertEqual(goals["per_90"], 2.67)  # 4 × 90 ÷ 135
        self.assertEqual(data["highlights"]["hat_tricks"], 1)
        self.assertEqual(data["highlights"]["clean_sheets"], 1)
        self.assertEqual(data["highlights"]["captain"], 1)
        self.assertEqual(
            [row["month"] for row in data["by_month"]],
            [f"{self.S}-03", f"{self.S}-05"],
        )
        self.assertEqual(data["best_matches"][0]["match_id"], str(self.first.id))
        self.assertEqual(
            [row["opponent_name"] for row in data["matches"]],
            ["Alpha", "Beta", "=HYPERLINK(1)"],
        )
        self.assertEqual(data["teams"], ["School XI"])
        self.assertEqual(data["seasons"], [self.today.year, self.S])

    def test_this_year_by_default(self):
        data = self.get(REPORT_URL).data["data"]

        self.assertEqual(data["season"], self.today.year)
        self.assertEqual(data["totals"]["matches"], 1)

    def test_a_year_that_is_not_one_is_refused(self):
        for season in ("banana", "all"):
            resp = self.get(REPORT_URL, season=season)
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_players_only_and_only_their_own(self):
        for url in (REPORT_URL, EXPORT_URL, SEASON_CARD_URL):
            self.assertEqual(self.get(url, user=self.coach).status_code, 403, url)
            self.assertEqual(
                self.get(url, user=self.orguser, org=self.org).status_code, 403, url
            )
        theirs = self.get(REPORT_URL, user=self.other, season=self.S).data["data"]
        self.assertEqual(theirs["totals"]["matches"], 0)

    def test_gated_by_the_plan(self):
        self.go_live()
        for url in (REPORT_URL, EXPORT_URL):
            self.assert_plan_required(
                self.get(url), FeatureKey.PERSON_MATCH_REPORT,
                plan="player_free", upgrade="player_pro",
            )

        self.grant(self.player, "player_pro")
        for url in (REPORT_URL, EXPORT_URL):
            self.assertEqual(self.get(url).status_code, status.HTTP_200_OK)


class ExportTests(ReportTestCase):

    def test_one_row_per_played_match_with_a_bom(self):
        resp, rows = self.rows(season=self.S)

        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertIn(f"goatza-matches-{self.S}.csv", resp["Content-Disposition"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["Date"], f"{self.S}-03-10")
        self.assertEqual(rows[0]["Team"], "School XI")
        self.assertEqual(rows[0]["Result"], "Win")
        self.assertEqual(
            (rows[0]["Team score"], rows[0]["Opponent score"]), ("4", "0")
        )
        self.assertEqual(rows[0]["Goals"], "3")
        self.assertEqual(rows[1]["Assists"], "")

    def test_every_season(self):
        _, rows = self.rows(season="all")
        self.assertEqual(len(rows), 4)

    def test_typed_text_never_runs_as_a_formula(self):
        _, rows = self.rows(season=self.S)
        self.assertEqual(rows[2]["Opponent"], "'=HYPERLINK(1)")


class CardTests(ReportTestCase):

    def card(self, entry, user=None):
        return self.get(f"/matches/{entry.id}/card", user=user)

    def test_a_played_match_has_a_card(self):
        data = self.card(self.first).data["data"]

        self.assertEqual(data["score_display"], "4–0")
        self.assertEqual(data["team"], "School XI")
        self.assertEqual(data["player"]["name"], "Player")
        self.assertEqual(data["player"]["position"], "Goalkeeper")
        self.assertEqual(data["highlights"], ["hat_trick", "clean_sheet", "captain"])

    def test_a_fixture_and_somebody_elses_match_do_not(self):
        self.assertEqual(self.card(self._fixture()).status_code, 404)
        self.assertEqual(self.card(self.first, user=self.other).status_code, 404)

    def test_designs_follow_the_plan(self):
        designs = self.card(self.first).data["data"]["designs"]
        self.assertEqual(len(designs["allowed"]), 4)

        self.go_live()
        designs = self.card(self.first).data["data"]["designs"]
        self.assertEqual(designs["allowed"], ["classic"])
        self.assertFalse(designs["can_hide_mark"])
        self.assertEqual(len(designs["all"]), 4)

        self.grant(self.player, "player_pro")
        designs = self.card(self.first).data["data"]["designs"]
        self.assertEqual(len(designs["allowed"]), 4)
        self.assertTrue(designs["can_hide_mark"])

    def test_the_season_card(self):
        data = self.get(SEASON_CARD_URL, season=self.S).data["data"]

        self.assertEqual(data["totals"]["goals"], 4)
        self.assertEqual(data["best_match"]["match_id"], str(self.first.id))

        empty = self.get(SEASON_CARD_URL, season=2001).data["data"]
        self.assertEqual(empty["totals"]["matches"], 0)
        self.assertIsNone(empty["best_match"])


class ScoredMatchesTests(ReportTestCase):
    """The totals and each month say how many matches their goals speak for."""

    def setUp(self):
        super().setUp()
        self.Y = self.today.year - 2
        self.scored = self._played(
            date=date(self.Y, 4, 1), team_score=3, opponent_score=1
        )
        for day in (2, 3):
            self._unscored(date=date(self.Y, 4, day))

    def groups(self):
        data = self.get(REPORT_URL, season=self.Y).data["data"]
        self.assertEqual(len(data["by_month"]), 1)
        card = self.get(SEASON_CARD_URL, season=self.Y).data["data"]
        return {
            "totals": data["totals"],
            "by_month": data["by_month"][0],
            "season card": card["totals"],
        }

    def test_one_of_three_has_a_score(self):
        for name, row in self.groups().items():
            with self.subTest(name):
                self.assert_score_total(row, scored=1, matches=3)

    def test_all_of_them(self):
        MatchEntry.objects.filter(status="played", team_score=None).update(
            team_score=0, opponent_score=0
        )
        for name, row in self.groups().items():
            with self.subTest(name):
                self.assert_score_total(row, scored=3, matches=3)

    def test_none_of_them(self):
        MatchEntry.objects.filter(id=self.scored.id).update(
            team_score=None, opponent_score=None
        )
        for name, row in self.groups().items():
            with self.subTest(name):
                self.assert_score_total(row, scored=0, matches=3, goals=(0, 0))

    def test_the_csv_has_the_columns_it_always_had(self):
        resp, rows = self.rows(season=self.Y)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            resp.content.decode("utf-8").lstrip("\ufeff").splitlines()[0].split(","),
            [
                "Date", "Kick-off", "Sport", "Team", "Opponent", "Result",
                "Team score", "Opponent score", "Decided on penalties",
                "Team penalties", "Opponent penalties", "Match type",
                "Competition", "Format", "Home / Away", "Venue", "Position",
                "Started / Came on", "Minutes", "Captain", "Player of the match",
                "Rating", "Goal details", "Video link", "Photos", "Notes",
            ],
        )
