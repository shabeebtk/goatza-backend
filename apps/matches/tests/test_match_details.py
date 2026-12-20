"""
What a match entry gained with the score: the team it was played for, the retry
key, photos and the Pro extras, the highlights, and the last meetings with an
opponent.
"""

import uuid
from datetime import timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.test import override_settings
from rest_framework import status

from apps.billing.catalog import FeatureKey
from apps.billing.tests.base import PlansMixin
from apps.matches.models import MatchEntry, MatchPhoto
from apps.matches.tests.base import MatchDiaryTestCase

MEDIA = "https://media.goatza.test"
VIDEO = "https://youtu.be/abc123"


class TeamTests(MatchDiaryTestCase):

    def test_a_career_entry_names_the_team(self):
        stint = self._career_entry(organization_name="Riverside Academy")

        data = self._create(body={"career_entry": str(stint.id)}).data["data"]

        self.assertEqual(data["team_display"], "Riverside Academy")
        self.assertEqual(data["career_entry"]["id"], str(stint.id))
        self.assertEqual(
            data["career_entry"]["organization_name"], "Riverside Academy"
        )

    def test_a_typed_team_is_kept_as_typed(self):
        data = self._create(body={"team_name": "  School XI "}).data["data"]

        self.assertEqual(data["team_name"], "School XI")
        self.assertEqual(data["team_display"], "School XI")
        self.assertIsNone(data["career_entry"])

    def test_the_new_fields_round_trip(self):
        wanted = {
            "venue_type": "away", "match_format": "seven",
            "competition_name": "Areekode Sevens", "venue": "Kottappadi",
            "appearance": "sub", "is_captain": True, "is_player_of_match": True,
            "timezone": "Asia/Dubai",
        }

        data = self._create(body=wanted).data["data"]

        self.assertEqual({key: data[key] for key in wanted}, wanted)

    def test_an_unknown_timezone_is_refused(self):
        resp = self._create(body={"timezone": "Mars/Olympus"})

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class ClientRefTests(MatchDiaryTestCase):

    def test_the_same_ref_twice_is_one_entry(self):
        ref = str(uuid.uuid4())

        first = self._create(body={"client_ref": ref})
        second = self._create(body={"client_ref": ref, "opponent_name": "Changed"})

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["data"]["id"], first.data["data"]["id"])
        self.assertEqual(second.data["data"]["opponent_name"], "")
        self.assertEqual(MatchEntry.objects.count(), 1)

    def test_two_players_can_use_the_same_ref(self):
        ref = str(uuid.uuid4())

        self._create(body={"client_ref": ref})
        resp = self._create(user=self.other, body={"client_ref": ref})

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

    def test_resending_a_deleted_entry_does_not_bring_it_back(self):
        ref = str(uuid.uuid4())
        made = self._create(body={"client_ref": ref}).data["data"]["id"]
        self._delete(made)

        resp = self._create(body={"client_ref": ref})

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(self._ids(self._list()), [])


@override_settings(MEDIA_PUBLIC_BASE_URL=MEDIA)
class PhotoTests(PlansMixin, MatchDiaryTestCase):

    def photos(self, count, user=None):
        user = user or self.player
        keys = [f"users/{user.id}/matches/{uuid.uuid4()}.webp" for _ in range(count)]
        return [{"url": f"{MEDIA}/{key}", "public_id": key} for key in keys]

    def test_five_photos_while_plans_are_off(self):
        five = self._create(body={"photos": self.photos(5)})
        six = self._create(body={"photos": self.photos(6)})

        self.assertEqual(five.status_code, status.HTTP_201_CREATED, five.data)
        self.assertEqual(len(five.data["data"]["photos"]), 5)
        self.assertIn(six.status_code, (400, 403), six.data)

    def test_free_has_one_and_pro_five_once_plans_are_live(self):
        self.go_live()
        two = self._create(body={"photos": self.photos(2)})
        self.assert_plan_limit(
            two, FeatureKey.PERSON_MATCH_PHOTOS, limit=1, used=1,
            plan="player_free", upgrade="player_pro",
        )
        one = self._create(body={"photos": self.photos(1)})
        self.assertEqual(one.status_code, status.HTTP_201_CREATED, one.data)

        self.grant(self.player, "player_pro")
        five = self._create(body={"photos": self.photos(5)})
        self.assertEqual(five.status_code, status.HTTP_201_CREATED, five.data)

    def test_a_downgrade_keeps_and_reorders_what_is_there(self):
        three = self.photos(3)
        made = self._create(body={"photos": three}).data["data"]
        self.go_live()

        kept = self._update(made["id"], {"photos": [three[2], three[0]]})

        self.assertEqual(kept.status_code, status.HTTP_200_OK, kept.data)
        self.assertEqual(
            [photo["public_id"] for photo in kept.data["data"]["photos"]],
            [three[2]["public_id"], three[0]["public_id"]],
        )

    def test_the_first_photo_is_mirrored_for_older_clients(self):
        two = self.photos(2)

        made = self._create(body={"photos": two}).data["data"]

        self.assertEqual(made["photo_url"], two[0]["url"])

    def test_an_older_clients_photo_replaces_only_the_first(self):
        two, new = self.photos(2), self.photos(1)[0]
        made = self._create(body={"photos": two}).data["data"]

        resp = self._update(
            made["id"],
            {"photo_url": new["url"], "photo_public_id": new["public_id"]},
        )

        self.assertEqual(
            [photo["public_id"] for photo in resp.data["data"]["photos"]],
            [new["public_id"], two[1]["public_id"]],
        )

    def test_somebody_elses_photo_is_refused(self):
        resp = self._create(body={"photos": self.photos(1, user=self.other)})

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class UpgradeMigrationTests(MatchDiaryTestCase):

    def run_fill(self):
        # The current models stand in for the historical ones: 0004 reads and
        # writes only columns that both have.
        import_module("apps.matches.migrations.0004_match_upgrade_data").fill(
            django_apps, None
        )

    def test_a_stored_photo_becomes_one_match_photo(self):
        entry = self._played()
        MatchEntry.objects.filter(pk=entry.pk).update(
            photo_url=f"{MEDIA}/users/1/a.webp", photo_public_id="users/1/a.webp"
        )
        self._played()

        self.run_fill()
        self.run_fill()  # safe to run again

        photo = MatchPhoto.objects.get()
        self.assertEqual(photo.match_entry_id, entry.pk)
        self.assertEqual(photo.url, f"{MEDIA}/users/1/a.webp")
        self.assertEqual(photo.public_id, "users/1/a.webp")
        self.assertEqual(photo.order, 0)

    def test_the_catalog_gets_its_singulars(self):
        self.run_fill()

        self.goals.refresh_from_db()
        self.assertEqual(self.goals.name_singular, "Goal")


class ProExtrasTests(PlansMixin, MatchDiaryTestCase):
    """The video link and goal details: refused when NEW, never taken away."""

    HEADER = [{"method": "header", "minute": 12}]

    def two_goals(self, **body):
        return {
            "team_score": 3, "opponent_score": 1,
            "stats": self._stat_payload((self.goals, 2)), **body,
        }

    def test_open_while_plans_are_off(self):
        resp = self._create(
            body=self.two_goals(video_url=VIDEO, goals=self.HEADER)
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["data"]["video_url"], VIDEO)
        self.assertEqual(
            [dict(goal) for goal in resp.data["data"]["goals"]],
            [{"method": "header", "method_label": "Header", "minute": 12}],
        )

    def test_free_is_refused_new_ones(self):
        self.go_live()

        for body, feature in (
            ({"video_url": VIDEO}, FeatureKey.PERSON_MATCH_VIDEO_LINK),
            ({"goals": self.HEADER}, FeatureKey.PERSON_MATCH_GOAL_DETAILS),
        ):
            self.assert_plan_required(
                self._create(body=self.two_goals(**body)), feature,
                plan="player_free", upgrade="player_pro",
            )

    def test_pro_has_both(self):
        self.go_live()
        self.grant(self.player, "player_pro")

        resp = self._create(
            body=self.two_goals(video_url=VIDEO, goals=self.HEADER)
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)

    def test_what_is_there_survives_a_downgrade(self):
        made = self._create(
            body=self.two_goals(video_url=VIDEO, goals=self.HEADER)
        ).data["data"]
        self.go_live()

        # The whole form comes back on an edit, extras unchanged.
        resp = self._update(made["id"], {
            "notes": "Rewatched", "video_url": VIDEO, "goals": self.HEADER,
        })

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["data"]["video_url"], VIDEO)
        self.assertEqual(len(resp.data["data"]["goals"]), 1)

        cleared = self._update(made["id"], {"video_url": "", "goals": []})
        self.assertEqual(cleared.status_code, status.HTTP_200_OK, cleared.data)

    def test_no_more_details_than_goals(self):
        resp = self._create(body=self.two_goals(goals=self.HEADER * 3))

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_video_link_must_be_https(self):
        resp = self._create(body={"video_url": "http://youtu.be/abc"})

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)


class HighlightTests(MatchDiaryTestCase):

    def highlights(self, **body):
        resp = self._create(body=body)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        return list(resp.data["data"]["highlights"])

    def test_a_hat_trick_is_three_goals(self):
        self.assertEqual(
            self.highlights(stats=self._stat_payload((self.goals, 2))), []
        )
        self.assertEqual(
            self.highlights(stats=self._stat_payload((self.goals, 3))),
            ["hat_trick"],
        )

    def test_a_clean_sheet_is_the_keepers_not_the_strikers(self):
        shut_out = {"team_score": 1, "opponent_score": 0}

        self.assertEqual(
            self.highlights(**shut_out, position=str(self.keeper.id)),
            ["clean_sheet"],
        )
        self.assertEqual(
            self.highlights(**shut_out, position=str(self.striker.id)), []
        )
        self.assertEqual(self.highlights(**shut_out), [])

    def test_a_defender_by_group_keeps_one_too(self):
        back = self.striker
        back.name, back.group = "Centre back", "Defenders"
        back.save()

        self.assertEqual(
            self.highlights(
                team_score=0, opponent_score=0, position=str(back.id)
            ),
            ["clean_sheet"],
        )

    def test_the_marks_the_player_makes(self):
        self.assertEqual(
            self.highlights(is_captain=True, is_player_of_match=True),
            ["player_of_match", "captain"],
        )

    def test_a_fixture_has_none(self):
        self.assertEqual(self.highlights(status="scheduled"), [])


class HeadToHeadTests(MatchDiaryTestCase):

    def preview(self, **fixture):
        self._fixture(**fixture)
        return self._results(self._upcoming())[0]["head_to_head_preview"]

    def test_the_last_three_newest_first(self):
        for days, score in ((40, 1), (30, 2), (20, 3), (10, 4)):
            self._played(
                date=self.today - timedelta(days=days),
                opponent_name="City FC", team_score=score, opponent_score=0,
            )

        rows = self.preview(opponent_name="City FC")

        self.assertEqual(
            [row["score_display"] for row in rows], ["4–0", "3–0", "2–0"]
        )
        self.assertEqual(rows[0]["result"], "win")

    def test_names_are_compared_without_case_or_spaces(self):
        self._played(opponent_name=" city fc ")

        self.assertEqual(len(self.preview(opponent_name="City FC")), 1)

    def test_only_the_same_sport_and_the_same_player(self):
        self._played(sport=self.cricket.id, opponent_name="City FC")
        self._played(actor=self.other_actor, opponent_name="City FC")

        self.assertEqual(self.preview(opponent_name="City FC"), [])

    def test_a_fixture_with_no_opponent_has_no_history(self):
        self._played(opponent_name="")

        self.assertEqual(self.preview(opponent_name=""), [])
