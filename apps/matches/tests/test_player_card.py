"""
GET /matches/card/player: the player card's payload
(``selectors/player_card_selectors.py``), and the billing migration that seeds
its plan switch (``billing/migrations/0014_player_card_designs.py``).

Matches here go straight to the table (``entry``): the card reads rows, and
the service's own rules have tests of their own. Every season is LAST year's
(``self.S``), so no date depends on the day the suite runs, except where the
default season is the point.
"""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from importlib import import_module
from itertools import count

from django.apps import apps as django_apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.serializers.public_profile_serializers import age_group_badge
from apps.badges.models import Badge, UserBadge
from apps.billing.catalog import FeatureKey
from apps.billing.models import Feature, PlanFeature
from apps.billing.tests.base import PlansMixin
from apps.careers.models import CareerEntry
from apps.cv.models import PlayerCVSettings
from apps.matches.models import MatchEntry, MatchEntryStat
from apps.matches.selectors.player_card_selectors import (
    MAX_MILESTONES,
    PLAYER_CARD_DESIGNS,
    crest_initials,
    position_short,
    tier_of,
)
from apps.matches.tests.base import MatchDiaryTestCase
from apps.sports.models import SportPosition, UserSportPosition

CARD_URL = "/matches/card/player"
SEASON_CARD_URL = "/matches/card/season"

K = FeatureKey
_badge_numbers = count(1)


class PlayerCardTestCase(PlansMixin, MatchDiaryTestCase):

    def setUp(self):
        super().setUp()
        self.S = self.today.year - 1
        # An adult. An unknown birthdate reads as a minor
        # (accounts.constants.is_minor), and a minor's card is the limited one.
        self.birthdate = date(self.today.year - 20, 1, 1)
        self.profile(birthdate=self.birthdate)

    # ---- requests ----

    def card(self, user=None, org=None, **params):
        headers = self._auth(user or self.player, org)
        return self.client.get(CARD_URL, params, **headers)

    def data(self, user=None, **params):
        params.setdefault("season", self.S)
        resp = self.card(user=user, **params)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        return resp.data["data"]

    # ---- rows ----

    def profile(self, **fields):
        profile = self.player.profile
        for name, value in fields.items():
            setattr(profile, name, value)
        profile.save()
        return profile

    def entry(self, on=None, *, goals=0, assists=0, user=None, **fields):
        """One played match, scored 5–1 unless the test says otherwise."""
        fields.setdefault("team_score", 5)
        fields.setdefault("opponent_score", 1)
        fields.setdefault("sport", self.football)
        fields.setdefault("status", MatchEntry.Status.PLAYED)
        fields.setdefault("result", MatchEntry.Result.WIN)
        row = MatchEntry.objects.create(
            user=user or self.player, date=on or date(self.S, 6, 1), **fields
        )
        for field, value in ((self.goals, goals), (self.assists, assists)):
            if value:
                MatchEntryStat.objects.create(
                    match_entry=row, stat_field=field, value=value
                )
        return row

    def entries(self, number, **fields):
        """``number`` matches on different days of the season, oldest first."""
        return [
            self.entry(date(self.S, 1, 1) + timedelta(days=day), **fields)
            for day in range(number)
        ]

    def earn(self, name="Playmaker", on=None, tier="silver", sports=(), user=None,
             first=None):
        """
        A badge earned (its latest tier) at noon UTC on ``on``; ``first`` is
        when its first tier came (an aware datetime), the same moment unless
        the test says otherwise.
        """
        badge = Badge.objects.create(
            key=f"player_card_test_{next(_badge_numbers)}",
            name=name,
            description="Counts things",
            icon="mdi:star",
            unit="matches",
            unit_singular="match",
            counter="matches_played",
        )
        if sports:
            badge.sports.set(sports)
        on = on or date(self.S, 6, 1)
        moment = datetime(on.year, on.month, on.day, 12, tzinfo=dt_timezone.utc)
        return UserBadge.objects.create(
            user=user or self.player,
            badge=badge,
            tier=tier,
            tiers_earned={tier: moment.isoformat()},
            earned_at=first or moment,
            upgraded_at=moment,
        )

    def plays(self, name, user=None):
        """``name`` becomes the player's primary football position."""
        position, _ = SportPosition.objects.get_or_create(
            sport=self.football, name=name
        )
        UserSportPosition.objects.create(
            user=user or self.player,
            sport=self.football,
            position=position,
            is_primary=True,
        )
        return position


class OwnerOnlyTests(PlayerCardTestCase):

    def test_the_card_is_the_callers_own(self):
        self.entries(3)

        mine = self.data()
        self.assertEqual(mine["player"]["username"], "player")
        self.assertEqual(mine["totals"]["matches"], 3)

        # There is no username to ask for: another player only ever gets theirs.
        theirs = self.data(user=self.other)
        self.assertEqual(theirs["player"]["username"], "other")
        self.assertEqual(theirs["totals"]["matches"], 0)
        self.assertIsNone(theirs["tier"])

    def test_nobody_else_gets_one(self):
        self.entries(3)

        self.assertEqual(self.card(user=self.coach).status_code, 403)
        self.assertEqual(self.card(user=self.orguser, org=self.org).status_code, 403)

        self.client.force_authenticate(user=None)
        resp = self.client.get(CARD_URL, {"season": self.S})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_season_is_parsed_as_the_season_card_parses_it(self):
        headers = self._auth(self.player)
        for raw in (None, "", str(self.S), "banana", "all", "1999", "-5"):
            params = {} if raw is None else {"season": raw}
            with self.subTest(season=raw):
                card = self.client.get(CARD_URL, params, **headers)
                season_card = self.client.get(SEASON_CARD_URL, params, **headers)
                self.assertEqual(card.status_code, season_card.status_code)
                if card.status_code == 200:
                    self.assertEqual(
                        card.data["data"]["season"],
                        season_card.data["data"]["season"],
                    )

        for raw in ("banana", "all"):
            resp = self.client.get(CARD_URL, {"season": raw}, **headers)
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(CARD_URL, **headers).data["data"]["season"],
            self.today.year,
        )

    def test_only_that_season_and_that_sport(self):
        self.entries(2)
        self.entry(date(self.S - 1, 6, 1))
        self.entry(date(self.S, 7, 1), sport=self.cricket, team_score=None,
                   opponent_score=None)

        self.assertEqual(self.data()["totals"]["matches"], 3)
        football = self.data(sport_id=str(self.football.id))
        self.assertEqual(football["totals"]["matches"], 2)


class TierTests(PlayerCardTestCase):

    def test_the_boundaries(self):
        expected = {
            0: None, 1: "starter", 4: "starter", 5: "bronze", 9: "bronze",
            10: "silver", 14: "silver", 15: "gold", 29: "gold", 30: "green",
            31: "green",
        }
        for matches, tier in expected.items():
            with self.subTest(matches=matches):
                self.assertEqual(tier_of(matches)[0], tier)
        self.assertEqual(tier_of(30)[1], "Goatza Green")

    def test_the_card_counts_the_seasons_matches(self):
        empty = self.data()
        self.assertIsNone(empty["tier"])
        self.assertIsNone(empty["tier_label"])

        self.entries(4)
        four = self.data()
        self.assertEqual((four["tier"], four["tier_label"]), ("starter", "Starter"))

        self.entry(date(self.S, 9, 1))
        five = self.data()
        self.assertEqual((five["tier"], five["tier_label"]), ("bronze", "Bronze"))

    def test_a_fixture_or_a_deleted_match_is_not_counted(self):
        self.entries(5)
        MatchEntry.objects.filter(user=self.player).order_by("date").first().delete()
        self.entry(is_deleted=True)
        self.entry(status=MatchEntry.Status.SCHEDULED, result=MatchEntry.Result.NA,
                   team_score=None, opponent_score=None)

        self.assertEqual(self.data()["tier"], "starter")


class RatingTests(PlayerCardTestCase):

    def test_two_rated_matches_are_not_enough_for_a_number(self):
        for rating in (5, 4):
            self.entry(self_rating=rating)
        self.entry()

        rating = self.data()["rating"]
        self.assertEqual(rating["rated_matches"], 2)
        self.assertEqual(rating["average"], 4.5)
        self.assertIsNone(rating["number"])

    def test_an_average_of_3_9_is_78(self):
        # Three whole-number ratings can't average 3.9 (3.7 or 4.0 are the
        # nearest), so ten do: nine 4s and a 3.
        for rating in [4] * 9 + [3]:
            self.entry(self_rating=rating)

        rating = self.data()["rating"]
        self.assertEqual(rating["rated_matches"], 10)
        self.assertEqual(rating["average"], 3.9)
        self.assertEqual(rating["number"], 78)

    def test_three_rated_matches_give_a_number_from_the_average_shown(self):
        for rating in (4, 4, 3):
            self.entry(self_rating=rating)

        rating = self.data()["rating"]
        # 11 / 3 = 3.666…, shown as 3.7, and 3.7 × 20 = 74 (not 73).
        self.assertEqual(rating["average"], 3.7)
        self.assertEqual(rating["number"], 74)

    def test_unrated_matches_do_not_count(self):
        for rating in (4, 4, 3):
            self.entry(self_rating=rating)
        self.entries(5)

        data = self.data()
        self.assertEqual(data["totals"]["matches"], 8)
        self.assertEqual(data["rating"]["rated_matches"], 3)
        self.assertEqual(data["rating"]["average"], 3.7)
        self.assertEqual(data["rating"]["number"], 74)

    def test_nothing_rated(self):
        self.entries(4)
        self.assertEqual(
            self.data()["rating"],
            {"average": None, "rated_matches": 0, "number": None},
        )


class HeadlineTests(PlayerCardTestCase):

    def test_goals_win_a_tie_with_assists(self):
        self.entry(goals=2, assists=1)
        self.entry(goals=1, assists=2)

        headline = self.data()["headline"]
        self.assertEqual(headline, {"key": "goals", "value": 3, "label": "Goals"})

    def test_more_assists_than_goals(self):
        self.entry(goals=1, assists=2)
        self.assertEqual(
            self.data()["headline"],
            {"key": "assists", "value": 2, "label": "Assists"},
        )

    def test_a_defender_with_the_most_clean_sheets(self):
        defender = self.plays("Defender")
        for day in (1, 2, 3):
            self.entry(date(self.S, 4, day), position=defender, opponent_score=0)
        self.entry(goals=1, assists=1, position=defender)

        data = self.data()
        self.assertTrue(data["player"]["keeps_clean_sheets"])
        self.assertEqual(data["highlights"]["clean_sheets"], 3)
        self.assertEqual(
            data["headline"],
            {"key": "clean_sheets", "value": 3, "label": "Clean sheets"},
        )

    def test_a_forwards_clean_sheets_are_ignored(self):
        self.plays("Forward")
        # Three in goal, all clean sheets, and one goal up front.
        for day in (1, 2, 3):
            self.entry(date(self.S, 4, day), position=self.keeper, opponent_score=0)
        self.entry(goals=1)

        data = self.data()
        self.assertFalse(data["player"]["keeps_clean_sheets"])
        self.assertEqual(data["highlights"]["clean_sheets"], 3)
        self.assertEqual(data["headline"], {"key": "goals", "value": 1, "label": "Goal"})

    def test_everything_at_zero_leads_with_the_matches(self):
        self.entries(2)
        self.assertEqual(
            self.data()["headline"],
            {"key": "matches", "value": 2, "label": "Matches"},
        )

    def test_no_match_at_all(self):
        self.assertEqual(
            self.data()["headline"],
            {"key": "matches", "value": 0, "label": "Matches"},
        )

    def test_one_of_anything_is_singular(self):
        self.entry()
        self.assertEqual(self.data()["headline"]["label"], "Match")


class MilestoneTests(PlayerCardTestCase):

    def setUp(self):
        super().setUp()
        self.big = self.entry(
            date(self.S, 3, 10), goals=3, is_player_of_match=True,
            opponent_name="Wayanad Youth", team_score=4, opponent_score=1,
        )
        self.motm = self.entry(
            date(self.S, 5, 5), is_player_of_match=True, opponent_name="Thrissur",
        )
        self.entry(date(self.S, 5, 20), goals=1)  # nothing to celebrate
        self.badge = self.earn("Playmaker", date(self.S, 6, 1))
        self.earn("Old one", date(self.S - 1, 6, 1))  # another season's

    def test_hat_tricks_player_of_the_match_and_badges_newest_first(self):
        data = self.data()

        self.assertEqual(
            [item["id"] for item in data["milestones"]],
            [
                f"badge:{self.badge.id}",
                f"match:{self.motm.id}:potm",
                f"match:{self.big.id}:hat_trick",
                f"match:{self.big.id}:potm",
            ],
        )
        badge, motm, hat_trick, _ = data["milestones"]
        self.assertEqual(badge["kind"], "badge")
        self.assertEqual(badge["title"], "Playmaker")
        self.assertEqual(badge["date"], f"{self.S}-06-01")
        self.assertEqual(
            badge["badge"], {"name": "Playmaker", "tier": "silver", "icon": "mdi:star"}
        )
        self.assertIsNone(badge["match"])
        self.assertEqual(motm["title"], "Player of the match")
        self.assertEqual(hat_trick["kind"], "hat_trick")
        self.assertEqual(hat_trick["title"], "Hat-trick hero")
        self.assertEqual(hat_trick["match"]["opponent_name"], "Wayanad Youth")
        self.assertEqual(hat_trick["match"]["score_display"], "4–1")
        self.assertEqual(hat_trick["match"]["goals"], 3)
        self.assertIsNone(hat_trick["badge"])

        # The old one is last season's: neither a milestone nor counted here.
        self.assertEqual(data["badges_earned"], 1)

    def test_the_newest_is_the_one_shown(self):
        self.assertEqual(self.data()["milestone"]["id"], f"badge:{self.badge.id}")

    def test_a_milestone_can_be_picked(self):
        wanted = f"match:{self.big.id}:potm"
        data = self.data(milestone=wanted)
        self.assertEqual(data["milestone"]["id"], wanted)
        self.assertEqual(data["milestone"]["kind"], "potm")

    def test_an_unknown_id_falls_back_to_the_newest(self):
        for unknown in ("match:nope:potm", f"badge:{self.badge.id}x", "x" * 80):
            with self.subTest(milestone=unknown[:20]):
                data = self.data(milestone=unknown)
                self.assertEqual(data["milestone"]["id"], f"badge:{self.badge.id}")

    def test_a_season_with_none(self):
        data = self.data(season=self.S - 2)
        self.assertEqual(data["milestones"], [])
        self.assertIsNone(data["milestone"])

    def test_at_most_ten(self):
        extra = [
            self.entry(date(self.S, 8, day), is_player_of_match=True)
            for day in range(1, 11)
        ]

        milestones = self.data()["milestones"]
        self.assertEqual(len(milestones), MAX_MILESTONES)
        self.assertEqual(milestones[0]["id"], f"match:{extra[-1].id}:potm")
        ids = {item["id"] for item in milestones}
        # The ten newest: August's ten. June's badge and the spring are left out.
        self.assertNotIn(f"badge:{self.badge.id}", ids)
        self.assertNotIn(f"match:{self.big.id}:hat_trick", ids)

    def test_a_badge_for_a_sport_they_do_not_play_is_not_theirs(self):
        self.earn("Cricket thing", date(self.S, 7, 1), sports=[self.cricket])
        data = self.data()
        # Playmaker only: the cricket one isn't theirs, the old one isn't this season's.
        self.assertEqual(data["badges_earned"], 1)
        self.assertNotIn("Cricket thing", [item["title"] for item in data["milestones"]])


class BadgesEarnedTests(PlayerCardTestCase):
    """
    "{n} badges earned" sits under "MY {season} SEASON": it counts the badges
    first earned in that season, in the player's own time zone.
    """

    def test_a_badge_from_the_year_before_counts_on_that_years_card_only(self):
        self.earn("Last year", date(self.S - 1, 9, 1))
        self.earn("This year", date(self.S, 2, 1))

        self.assertEqual(self.data()["badges_earned"], 1)
        self.assertEqual(self.data(season=self.S - 1)["badges_earned"], 1)
        self.assertEqual(self.data(season=self.S - 2)["badges_earned"], 0)

    def test_a_new_tier_is_not_a_new_badge(self):
        # First earned last year, upgraded this year: this year's moment, last
        # year's badge.
        upgraded = self.earn(
            "Goal Getter", date(self.S, 4, 1), tier="gold",
            first=datetime(self.S - 1, 11, 1, 12, tzinfo=dt_timezone.utc),
        )

        this_season = self.data()
        self.assertEqual(this_season["badges_earned"], 0)
        self.assertIn(
            f"badge:{upgraded.id}", [item["id"] for item in this_season["milestones"]]
        )
        self.assertEqual(self.data(season=self.S - 1)["badges_earned"], 1)

    def test_the_year_is_the_players_own(self):
        from apps.training.models import TrainingSettings

        TrainingSettings.objects.update_or_create(
            user=self.player, defaults={"timezone": "Asia/Kolkata"}
        )
        # 20:00 UTC on 31 December is already 1 January in India.
        self.earn(
            "New Year", date(self.S, 1, 1),
            first=datetime(self.S - 1, 12, 31, 20, tzinfo=dt_timezone.utc),
        )

        self.assertEqual(self.data()["badges_earned"], 1)
        self.assertEqual(self.data(season=self.S - 1)["badges_earned"], 0)


class ProfileFieldTests(PlayerCardTestCase):

    def test_position_short(self):
        expected = {
            "Forward": "FWD", "Midfielder": "MID", "Defender": "DEF",
            "Goalkeeper": "GK", "goalkeeper": "GK", "Striker": "STR",
            "Left Wing": "LW", "Wicket Keeper": "WK", "All-Rounder": "AR",
            "": None, None: None,
        }
        for name, short in expected.items():
            with self.subTest(position=name):
                self.assertEqual(position_short(name), short)

    def test_crest_initials(self):
        expected = {
            "Kozhikode Football Academy": "KFA",
            "Calicut FC U19": "CF",
            "Malappuram": "MA",
            "  ": "",
            "": "",
            None: "",
        }
        for name, initials in expected.items():
            with self.subTest(club=name):
                self.assertEqual(crest_initials(name), initials)

    def test_everything_filled_in(self):
        self.profile(
            height_cm=176, weight_kg="68.50", city=" Kozhikode ",
            country_code="in", profile_photo="https://media.example.com/me.jpg",
        )
        self.plays("Goalkeeper")
        self._career_entry(
            organization_name="Kozhikode Football Academy", is_current=True,
            start_date=date(self.S, 1, 1),
        )

        player = self.data()["player"]
        self.assertEqual(player["name"], "Player")
        self.assertEqual(player["photo_url"], "https://media.example.com/me.jpg")
        self.assertEqual(player["position"], "Goalkeeper")
        self.assertEqual(player["position_short"], "GK")
        self.assertTrue(player["keeps_clean_sheets"])
        self.assertEqual(player["birth_year"], self.birthdate.year)
        self.assertEqual(player["age_group"], age_group_badge(self.birthdate))
        self.assertEqual(player["height_cm"], 176)
        self.assertEqual(player["weight_kg"], 68.5)
        self.assertEqual(player["city"], "Kozhikode")
        self.assertEqual(player["country_code"], "IN")
        self.assertEqual(
            player["club"], {"name": "Kozhikode Football Academy", "initials": "KFA"}
        )
        self.assertFalse(player["is_limited_view"])

    def test_empty_fields_are_null(self):
        player = self.data()["player"]
        for field in (
            "photo_url", "position", "position_short", "height_cm", "weight_kg",
            "city", "country_code", "club",
        ):
            with self.subTest(field=field):
                self.assertIsNone(player[field])
        self.assertFalse(player["keeps_clean_sheets"])
        self.assertEqual(player["birth_year"], self.birthdate.year)

    def test_the_club_is_a_current_one(self):
        self._career_entry(
            organization_name="Old Town FC", start_date=date(2020, 1, 1),
            end_date=date(2021, 1, 1),
        )
        self.assertIsNone(self.data()["player"]["club"])

        self._career_entry(organization_name="Calicut FC U19", start_date=date(2022, 1, 1))
        self.assertEqual(
            self.data()["player"]["club"], {"name": "Calicut FC U19", "initials": "CF"}
        )

        # A verified current stint beats a claimed one that started later.
        self._career_entry(
            organization_name="Dream FC", start_date=date(2021, 6, 1),
            verification_status=CareerEntry.VerificationStatus.VERIFIED,
        )
        self.assertEqual(self.data()["player"]["club"]["initials"], "DF")

    def test_a_minors_card_is_the_limited_one(self):
        self.profile(
            birthdate=date(self.today.year - 15, 1, 1), height_cm=160,
            weight_kg="50.00", city="Kozhikode", country_code="IN",
            profile_photo="https://media.example.com/me.jpg",
        )

        player = self.data()["player"]
        self.assertTrue(player["is_limited_view"])
        for field in ("photo_url", "age_group", "birth_year", "height_cm", "weight_kg"):
            with self.subTest(field=field):
                self.assertIsNone(player[field])
        # Not personal enough to withhold: the town and the flag stay.
        self.assertEqual(player["city"], "Kozhikode")
        self.assertEqual(player["country_code"], "IN")
        self.assertFalse(player["cv_public"])

    def test_no_birthdate_is_a_minor_too(self):
        self.profile(birthdate=None)
        player = self.data()["player"]
        self.assertTrue(player["is_limited_view"])
        self.assertIsNone(player["birth_year"])

    def test_cv_public_needs_the_cv_and_the_profile(self):
        # No settings row is the default: the CV is on.
        self.assertTrue(self.data()["player"]["cv_public"])

        settings = PlayerCVSettings.objects.create(user=self.player, is_enabled=False)
        self.assertFalse(self.data()["player"]["cv_public"])

        settings.is_enabled = True
        settings.save()
        self.assertTrue(self.data()["player"]["cv_public"])

        self.profile(is_public_profile=False)
        self.assertFalse(self.data()["player"]["cv_public"])


class DesignTests(PlayerCardTestCase):

    def designs(self):
        return self.data()["designs"]

    def test_the_feature_on_gives_all_five(self):
        designs = self.designs()
        self.assertEqual(designs["allowed"], list(PLAYER_CARD_DESIGNS))
        self.assertEqual(
            designs["all"], ["ultimate", "black", "milestone", "scout", "retro"]
        )
        self.assertFalse(designs["can_hide_mark"])

    def test_switched_off_for_the_account_leaves_ultimate(self):
        self.go_live()
        designs = self.designs()
        self.assertEqual(designs["allowed"], ["ultimate"])
        self.assertEqual(designs["all"], list(PLAYER_CARD_DESIGNS))
        self.assertFalse(designs["can_hide_mark"])

        self.grant(self.player, "player_pro")
        self.assertEqual(self.designs()["allowed"], list(PLAYER_CARD_DESIGNS))

        self.override(self.player, K.PERSON_PLAYER_CARD_DESIGNS, enabled=False)
        designs = self.designs()
        self.assertEqual(designs["allowed"], ["ultimate"])
        self.assertFalse(designs["can_hide_mark"])

    def test_the_card_itself_is_never_behind_the_plan(self):
        self.go_live()
        self.assertEqual(self.card(season=self.S).status_code, status.HTTP_200_OK)


class QueryCountTests(PlayerCardTestCase):

    def queries(self):
        with CaptureQueriesContext(connection) as context:
            data = self.data()
        return len(context), data

    def test_flat_with_30_matches_and_10_badges(self):
        self.plays("Goalkeeper")
        self._career_entry(organization_name="Dream FC")
        self.entry(date(self.S, 1, 1), goals=3, assists=1, self_rating=4,
                   is_player_of_match=True, position=self.keeper)
        self.earn("First", date(self.S, 1, 2))
        self.data()  # the plan catalog and the like go into the cache

        small, _ = self.queries()

        for day in range(1, 30):
            self.entry(
                date(self.S, 2, 1) + timedelta(days=day), goals=3, assists=1,
                self_rating=4, is_player_of_match=True, position=self.keeper,
                opponent_score=day % 2,
            )
        for number in range(9):
            self.earn(f"Badge {number}", date(self.S, 3, 1) + timedelta(days=number))

        big, data = self.queries()
        self.assertEqual(big, small)

        self.assertEqual(data["totals"]["matches"], 30)
        self.assertEqual(data["tier"], "green")
        self.assertEqual(data["tier_label"], "Goatza Green")
        self.assertEqual(data["badges_earned"], 10)
        self.assertEqual(len(data["milestones"]), MAX_MILESTONES)
        self.assertLessEqual(big, 25)


class PlayerCardFeatureMigrationTests(PlansMixin, APITestCase):
    """0014: seeds ``person.player_card_designs`` once and never overwrites it."""

    migration = "apps.billing.migrations.0014_player_card_designs"
    key = str(K.PERSON_PLAYER_CARD_DESIGNS)

    def launch(self):
        import_module(self.migration).launch(django_apps, None)

    def person_keys(self):
        return list(
            Feature.objects.filter(audience="person")
            .order_by("sort_order", "key").values_list("key", flat=True)
        )

    def values(self):
        return {
            row.plan.key: (row.enabled, row.display)
            for row in PlanFeature.objects.select_related("plan").filter(
                feature__key=self.key
            )
        }

    def test_the_switch_and_its_plan_values(self):
        feature = Feature.objects.get(key=self.key)
        self.assertEqual(feature.audience, "person")
        self.assertEqual(feature.kind, "switch")
        self.assertEqual(feature.name, "Player card designs")
        self.assertTrue(feature.default_enabled)
        self.assertEqual(
            self.values(),
            {"player_free": (False, "Ultimate"), "player_pro": (True, "5 designs")},
        )

    def test_it_follows_the_match_card_designs(self):
        keys = self.person_keys()
        after = keys.index(str(K.PERSON_MATCH_CARD_DESIGNS))
        self.assertEqual(keys[after + 1], self.key)

    def test_running_it_again_changes_nothing(self):
        before = (self.person_keys(), self.values())
        self.launch()
        self.launch()
        self.assertEqual((self.person_keys(), self.values()), before)
        self.assertEqual(Feature.objects.filter(key=self.key).count(), 1)
        self.assertEqual(PlanFeature.objects.filter(feature__key=self.key).count(), 2)

    def test_a_row_it_creates_lands_after_the_match_card_designs(self):
        PlanFeature.objects.filter(feature__key=self.key).delete()
        Feature.objects.filter(key=self.key).delete()
        match_cards = Feature.objects.get(key=str(K.PERSON_MATCH_CARD_DESIGNS))
        below = list(
            Feature.objects.filter(
                audience="person", sort_order__gt=match_cards.sort_order
            ).values_list("key", "sort_order")
        )

        self.launch()

        created = Feature.objects.get(key=self.key)
        self.assertEqual(created.sort_order, match_cards.sort_order + 1)
        self.assertEqual(len(self.values()), 2)
        moved = dict(
            Feature.objects.filter(key__in=[key for key, _ in below])
            .values_list("key", "sort_order")
        )
        for key, sort_order in below:
            self.assertEqual(moved[key], sort_order + 10, key)
        keys = self.person_keys()
        self.assertEqual(keys[keys.index(str(K.PERSON_MATCH_CARD_DESIGNS)) + 1], self.key)

    def test_an_edited_row_is_not_overwritten(self):
        Feature.objects.filter(key=self.key).update(
            name="Card looks", sort_order=999, default_enabled=False
        )
        PlanFeature.objects.filter(
            feature__key=self.key, plan__key="player_free"
        ).update(enabled=True, display="Every look")
        others = dict(
            Feature.objects.exclude(key=self.key).values_list("key", "sort_order")
        )

        self.launch()

        feature = Feature.objects.get(key=self.key)
        self.assertEqual(
            (feature.name, feature.sort_order, feature.default_enabled),
            ("Card looks", 999, False),
        )
        self.assertEqual(self.values()["player_free"], (True, "Every look"))
        self.assertEqual(
            dict(Feature.objects.exclude(key=self.key).values_list("key", "sort_order")),
            others,
        )
