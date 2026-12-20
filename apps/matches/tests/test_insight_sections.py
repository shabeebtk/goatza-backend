"""
The sections advanced stats gained with the score: formats, home and away, the
opponents, this season against last, and how the goals were scored. Worked out
by hand, like ``test_insights``.
"""

from datetime import date

from apps.matches.services.match_services import MatchService
from apps.matches.tests.test_insights import InsightsTestCase


class SectionTests(InsightsTestCase):

    def setUp(self):
        super().setUp()
        # Real scores for m1 and m2, and where, in what, and how.
        MatchService.update_match(
            self.actor, self.m1.id, team_score=3, opponent_score=1,
            venue_type="home", match_format="seven", opponent_name="City FC",
            goals=[{"method": "header", "minute": 10}, {"method": "penalty"}],
        )
        MatchService.update_match(
            self.actor, self.m2.id, team_score=2, opponent_score=2,
            venue_type="away", opponent_name=" city fc",
            goals=[{"method": "header"}],
        )

    def test_by_format_and_venue(self):
        data = self.data(season=self.S)

        formats = {row["match_format"]: row for row in data["by_format"]}
        self.assertEqual(formats["seven"]["matches"], 1)
        self.assertEqual(formats["eleven"]["matches"], 2)
        self.assertEqual(
            (formats["seven"]["goals_for"], formats["seven"]["goals_against"]),
            (3, 1),
        )

        # m3 never said where: it is in neither row.
        venues = {row["venue_type"]: row for row in data["by_venue_type"]}
        self.assertEqual(set(venues), {"home", "away"})
        self.assertEqual(venues["home"]["wins"], 1)
        self.assertEqual(venues["away"]["draws"], 1)

    def test_head_to_head_joins_the_spellings_of_one_opponent(self):
        rows = self.data(season=self.S)["head_to_head"]

        self.assertEqual(len(rows), 2)
        city = rows[0]
        self.assertEqual(city["opponent_name"].lower(), "city fc")
        self.assertEqual(
            (city["matches"], city["wins"], city["draws"], city["losses"]),
            (2, 1, 1, 0),
        )
        self.assertEqual((city["goals_for"], city["goals_against"]), (5, 3))
        self.assertEqual((city["my_goals"], city["my_assists"]), (3, 1))
        self.assertEqual(city["last_played"], date(self.S, 3, 20).isoformat())

    def test_season_compare(self):
        compare = self.data(season=self.S)["season_compare"]

        self.assertEqual(
            (compare["season"], compare["previous_season"]), (self.S, self.P)
        )
        now, last = compare["this"], compare["last"]
        self.assertEqual((now["matches"], now["goals"], now["win_pct"]), (3, 6, 33))
        self.assertEqual(now["goals_per_90"], 2.0)
        self.assertEqual(
            (last["matches"], last["goals"], last["win_pct"]), (2, 1, 50)
        )
        self.assertEqual(last["goals_per_90"], 0.5)

    def test_nothing_the_year_before_is_null(self):
        self.assertIsNone(self.data(season=self.P)["season_compare"]["last"])

    def test_goals_by_method(self):
        self.assertEqual(
            self.data(season=self.S)["goals_by_method"],
            [
                {"method": "header", "label": "Header", "goals": 2},
                {"method": "penalty", "label": "Penalty", "goals": 1},
            ],
        )

    def test_open_while_plans_are_off(self):
        self.assertFalse(self.data(season=self.S)["locked"])

    def test_once_plans_are_live_free_is_locked_and_pro_has_every_section(self):
        self.go_live()
        locked = self.data(season=self.S)
        self.assertTrue(locked["locked"])
        self.assertNotIn("head_to_head", locked)

        self.pro()
        data = self.data(season=self.S)
        for section in (
            "by_format", "by_venue_type", "head_to_head", "season_compare",
            "goals_by_method",
        ):
            self.assertTrue(data[section], section)
