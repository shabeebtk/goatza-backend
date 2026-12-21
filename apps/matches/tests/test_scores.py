"""
The score: required on every played football match, and the source of its
result. An entry logged before scores existed stays readable, and asks for one
the first time it is edited.
"""

from rest_framework import status

from apps.matches.models import MatchEntry
from apps.sports.models import Sport
from apps.matches.services.match_services import (
    GOALS_AND_ASSISTS_OVER_SCORE,
    GOALS_OVER_SCORE,
    PENALTIES_NEED_A_DRAW,
    SCORE_REQUIRED,
)
from apps.matches.tests.base import MatchDiaryTestCase

NO_SCORE = {"team_score": None, "opponent_score": None}


class ScoreTestCase(MatchDiaryTestCase):

    def create(self, **body):
        return self._create(body=body)

    def created(self, **body):
        resp = self.create(**body)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        return resp.data["data"]

    def assert_refused(self, resp, message=None):
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.data)
        if message:
            self.assertIn(message, resp.data["message"])

    def old_entry(self, **fields):
        """A row from before 0003: a result somebody picked, and no score."""
        return MatchEntry.objects.create(
            user=self.player, sport=self.football, date=self.today,
            status=MatchEntry.Status.PLAYED, result=MatchEntry.Result.WIN, **fields,
        )


class ScoreRequiredTests(ScoreTestCase):

    def test_a_played_match_without_a_score_is_refused(self):
        self.assert_refused(self.create(result="win", **NO_SCORE), SCORE_REQUIRED)
        self.assertFalse(MatchEntry.objects.exists())

    def test_half_a_score_is_refused(self):
        self.assert_refused(
            self.create(team_score=2, opponent_score=None), SCORE_REQUIRED
        )
        self.assert_refused(
            self.create(team_score=None, opponent_score=2), SCORE_REQUIRED
        )

    def test_a_fixture_marked_played_without_a_score_is_refused(self):
        fixture = self._fixture()

        self.assert_refused(
            self._update(fixture.id, {"status": "played"}), SCORE_REQUIRED
        )

        fixture.refresh_from_db()
        self.assertEqual(fixture.status, MatchEntry.Status.SCHEDULED)

    def test_a_fixture_is_played_with_its_score(self):
        fixture = self._fixture()

        resp = self._update(
            fixture.id, {"status": "played", "team_score": 2, "opponent_score": 2}
        )

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["data"]["result"], "draw")
        self.assertEqual(resp.data["data"]["score_display"], "2–2")

    def test_a_fixture_cannot_carry_a_score(self):
        self.assert_refused(
            self.create(status="scheduled", team_score=1, opponent_score=0), "score"
        )

    def test_a_score_out_of_range_is_refused(self):
        self.assert_refused(self.create(team_score=100, opponent_score=0))
        self.assert_refused(self.create(team_score=-1, opponent_score=0))

    def test_a_sport_without_goals_keeps_its_picked_result(self):
        data = self.created(sport=str(self.cricket.id), result="win")

        self.assertEqual(data["result"], "win")
        self.assertIsNone(data["score_display"])


class OldEntryTests(ScoreTestCase):

    def test_it_is_still_listed_with_its_result(self):
        entry = self.old_entry()

        row = self._results(self._list())[0]

        self.assertEqual(row["id"], str(entry.id))
        self.assertEqual(row["result"], "win")
        self.assertIsNone(row["score_display"])

    def test_editing_it_without_a_score_is_refused(self):
        entry = self.old_entry()

        self.assert_refused(
            self._update(entry.id, {"notes": "Rainy"}), SCORE_REQUIRED
        )

    def test_editing_it_with_a_score_derives_the_result_again(self):
        entry = self.old_entry()

        resp = self._update(entry.id, {"team_score": 0, "opponent_score": 1})

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["data"]["result"], "loss")


class ResultTests(ScoreTestCase):

    def test_the_score_decides_the_result(self):
        for team, opponent, result in ((3, 1, "win"), (0, 2, "loss"), (1, 1, "draw")):
            data = self.created(team_score=team, opponent_score=opponent)
            self.assertEqual(data["result"], result)
            self.assertEqual(data["score_display"], f"{team}–{opponent}")

    def test_a_sent_result_never_beats_the_score(self):
        self.assertEqual(
            self.created(team_score=0, opponent_score=4, result="win")["result"],
            "loss",
        )

    def test_the_shootout_decides_a_level_match(self):
        data = self.created(
            team_score=1, opponent_score=1, decided_on_penalties=True,
            team_penalties=4, opponent_penalties=3,
        )

        self.assertEqual(data["result"], "win")
        self.assertEqual(data["score_display"], "1–1 (4–3 pens)")
        self.assertIn("penalty_win", data["highlights"])

    def test_losing_the_shootout_is_a_loss(self):
        data = self.created(
            team_score=1, opponent_score=1, decided_on_penalties=True,
            team_penalties=2, opponent_penalties=3,
        )

        self.assertEqual(data["result"], "loss")
        self.assertNotIn("penalty_win", data["highlights"])

    def test_penalties_need_a_level_score(self):
        self.assert_refused(
            self.create(
                team_score=2, opponent_score=1, decided_on_penalties=True,
                team_penalties=4, opponent_penalties=3,
            ),
            PENALTIES_NEED_A_DRAW,
        )

    def test_a_shootout_has_both_scores_and_a_winner(self):
        level = {"team_score": 0, "opponent_score": 0, "decided_on_penalties": True}

        self.assert_refused(self.create(**level, team_penalties=4))
        self.assert_refused(
            self.create(**level, team_penalties=4, opponent_penalties=4)
        )

    def test_turning_penalties_off_clears_the_shootout(self):
        entry = self._played(
            team_score=1, opponent_score=1, decided_on_penalties=True,
            team_penalties=4, opponent_penalties=3,
        )

        resp = self._update(entry.id, {"decided_on_penalties": False})

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["data"]["result"], "draw")
        self.assertIsNone(resp.data["data"]["team_penalties"])


class GoalsWithinTheScoreTests(ScoreTestCase):

    def test_my_goals_cannot_beat_the_teams(self):
        self.assert_refused(
            self.create(
                team_score=1, opponent_score=0,
                stats=self._stat_payload((self.goals, 2)),
            ),
            GOALS_OVER_SCORE,
        )

    def test_lowering_the_score_under_my_goals_is_refused(self):
        entry = self._played(
            team_score=3, opponent_score=0,
            stats=[{"stat_field": self.goals.id, "value": 3}],
        )

        self.assert_refused(
            self._update(entry.id, {"team_score": 2}), GOALS_OVER_SCORE
        )

    def test_all_the_teams_goals_can_be_mine(self):
        self.created(
            team_score=2, opponent_score=0,
            stats=self._stat_payload((self.goals, 2)),
        )


class GoalsAndAssistsWithinTheScoreTests(ScoreTestCase):
    """
    One player can't score and assist the same goal, so with a sport that has
    both stats their goals + assists can't beat the team's score.
    """

    def stats(self, goals=None, assists=None):
        pairs = []
        if goals is not None:
            pairs.append((self.goals, goals))
        if assists is not None:
            pairs.append((self.assists, assists))
        return self._stat_payload(*pairs)

    def stored(self, *, team_score, goals, assists):
        return self._played(
            team_score=team_score, opponent_score=1,
            stats=[
                {"stat_field": self.goals.id, "value": goals},
                {"stat_field": self.assists.id, "value": assists},
            ],
        )

    def test_goals_and_assists_up_to_the_score_are_saved(self):
        self.created(team_score=3, opponent_score=1, stats=self.stats(2, 1))

    def test_goals_and_assists_over_the_score_are_refused(self):
        self.assert_refused(
            self.create(team_score=3, opponent_score=1, stats=self.stats(2, 2)),
            GOALS_AND_ASSISTS_OVER_SCORE,
        )
        self.assertFalse(MatchEntry.objects.exists())

    def test_too_many_goals_keeps_the_goals_message(self):
        resp = self.create(team_score=3, opponent_score=1, stats=self.stats(4, 0))

        self.assert_refused(resp, GOALS_OVER_SCORE)
        self.assertNotIn(GOALS_AND_ASSISTS_OVER_SCORE, resp.data["message"])

    def test_an_assist_in_a_goalless_draw_is_refused(self):
        self.assert_refused(
            self.create(team_score=0, opponent_score=0, stats=self.stats(assists=1)),
            GOALS_AND_ASSISTS_OVER_SCORE,
        )

    def test_lowering_only_the_score_is_checked_against_the_stored_stats(self):
        entry = self.stored(team_score=3, goals=2, assists=1)

        self.assert_refused(
            self._update(entry.id, {"team_score": 2}), GOALS_AND_ASSISTS_OVER_SCORE
        )
        entry.refresh_from_db()
        self.assertEqual(entry.team_score, 3)

    def test_changing_only_the_stats_is_checked_against_the_stored_score(self):
        entry = self.stored(team_score=3, goals=2, assists=0)

        self.assert_refused(
            self._update(entry.id, {"stats": self.stats(2, 2)}),
            GOALS_AND_ASSISTS_OVER_SCORE,
        )
        resp = self._update(entry.id, {"stats": self.stats(2, 1)})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

    def test_a_sport_without_a_score_has_no_limit(self):
        self.created(
            sport=str(self.cricket.id), result="win",
            stats=self._stat_payload((self.wickets, 5)),
        )

    def test_a_fixture_has_no_score_and_no_limit(self):
        fixture = self._fixture()

        # A fixture carries no stats at all; marking it played with stats
        # inside its new score is fine, and over it is refused.
        resp = self._update(fixture.id, {
            "status": "played", "team_score": 1, "opponent_score": 0,
            "stats": self.stats(1, 0),
        })
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

    def test_a_sport_with_goals_but_no_assists_keeps_only_the_goals_rule(self):
        hockey = Sport.objects.create(name="Hockey", icon_name="mdi:hockey-sticks")
        hockey_goals = self._stat_field(hockey, "Goals", "G", order=1, is_primary=True)
        hockey_saves = self._stat_field(hockey, "Saves", "S", order=2)

        self.created(
            sport=str(hockey.id), team_score=2, opponent_score=0,
            stats=self._stat_payload((hockey_goals, 2), (hockey_saves, 9)),
        )
        self.assert_refused(
            self.create(
                sport=str(hockey.id), team_score=2, opponent_score=0,
                stats=self._stat_payload((hockey_goals, 3)),
            ),
            GOALS_OVER_SCORE,
        )

    def test_a_retired_assists_stat_does_not_bring_the_rule(self):
        self.assists.is_active = False
        self.assists.save(update_fields=["is_active"])
        entry = MatchEntry.objects.create(
            user=self.player, sport=self.football, date=self.today,
            status=MatchEntry.Status.PLAYED, team_score=2, opponent_score=0,
            result=MatchEntry.Result.WIN,
        )
        entry.stats.create(stat_field=self.goals, value=2)
        entry.stats.create(stat_field=self.assists, value=2)

        resp = self._update(entry.id, {"notes": "Old assists stay"})

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

    def test_shootout_goals_do_not_count(self):
        pens = {"decided_on_penalties": True, "team_penalties": 4, "opponent_penalties": 3}

        self.created(team_score=1, opponent_score=1, stats=self.stats(1, 0), **pens)
        self.assert_refused(
            self.create(team_score=1, opponent_score=1, stats=self.stats(1, 1), **pens),
            GOALS_AND_ASSISTS_OVER_SCORE,
        )
