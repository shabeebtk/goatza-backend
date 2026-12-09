import datetime
import uuid
from unittest.mock import patch

from apps.training import catalog
from apps.training.models import Exercise, ExerciseMedia
from apps.training.tests.base import BASE, TrainingTestBase


def names(response):
    return [row["name"] for row in response.data["data"]["results"]]


class LibraryListTests(TrainingTestBase):

    def test_the_list_is_the_primary_sports_library_by_default(self):
        cricket_only = self.library("bowling", "Bowling", self.strength,
                                    catalog_measure="reps", sports=[self.cricket])
        response = self.client.get(f"{BASE}/exercises")
        self.assertEqual(response.status_code, 200, response.data)
        listed = names(response)
        self.assertIn("Toe taps", listed)      # football
        self.assertIn("Squats", listed)        # every sport
        self.assertNotIn(cricket_only.name, listed)

        listed = names(self.client.get(f"{BASE}/exercises", {"sport_id": str(self.cricket.id)}))
        self.assertIn("Bowling", listed)
        self.assertNotIn("Toe taps", listed)

    def test_unpublished_and_other_peoples_custom_rows_never_show(self):
        self.library("draft", "Draft drill", self.strength, catalog_measure="reps", published=False)
        other = self.make_player("ben")
        Exercise(owner=other, name="Ben's drill", category=self.strength,
                 measure="reps", access=catalog.FREE, is_published=False, default_reps=10).save()
        listed = names(self.client.get(f"{BASE}/exercises"))
        self.assertNotIn("Draft drill", listed)
        self.assertNotIn("Ben's drill", listed)

    def test_filters(self):
        listed = names(self.client.get(f"{BASE}/exercises", {"category": "strength"}))
        self.assertEqual(set(listed), {"Squats", "Goblet squat"})
        listed = names(self.client.get(f"{BASE}/exercises", {"measure": "made_attempts"}))
        self.assertEqual(listed, ["Shots on target"])
        listed = names(self.client.get(f"{BASE}/exercises", {"q": "gob"}))
        self.assertEqual(listed, ["Goblet squat"])

    def test_a_bad_filter_or_cursor_is_invalid(self):
        self.assert_error(self.client.get(f"{BASE}/exercises", {"cursor": "nope"}),
                          400, "invalid", "cursor")
        self.assert_error(self.client.get(f"{BASE}/exercises", {"level": "galactic"}),
                          400, "invalid", "level")

    def test_pages_of_thirty(self):
        for index in range(32):
            self.library(f"extra-{index}", f"Extra {index:02d}", self.strength, catalog_measure="reps")
        first = self.client.get(f"{BASE}/exercises").data["data"]
        self.assertEqual(len(first["results"]), 30)
        self.assertTrue(first["next_cursor"])
        second = self.client.get(f"{BASE}/exercises", {"cursor": first["next_cursor"]}).data["data"]
        seen = {row["id"] for row in first["results"]} | {row["id"] for row in second["results"]}
        self.assertEqual(len(seen), len(first["results"]) + len(second["results"]))
        self.assertIsNone(second["next_cursor"])


class LibraryDetailTests(TrainingTestBase):

    def test_a_pro_drill_is_locked_on_free_once_plans_are_live(self):
        url = f"{BASE}/exercises/{self.pro_drill.id}"
        open_data = self.client.get(url).data["data"]
        self.assertFalse(open_data["locked"])
        self.assertEqual(open_data["steps"], ["One", "Two"])

        self.go_live()
        locked = self.client.get(url).data["data"]
        self.assertTrue(locked["locked"])
        self.assertEqual(locked["steps"], [])
        self.assertEqual(locked["cues"], [])
        self.assertEqual(locked["media"], [])

        self.grant(self.player, "player_pro")
        self.assertFalse(self.client.get(url).data["data"]["locked"])

    def test_unknown_or_unpublished_is_not_found(self):
        self.assert_error(self.client.get(f"{BASE}/exercises/{uuid.uuid4()}"), 404, "not_found")
        draft = self.library("draft", "Draft", self.strength, catalog_measure="reps", published=False)
        self.assert_error(self.client.get(f"{BASE}/exercises/{draft.id}"), 404, "not_found")

    def test_the_detail_carries_bests_and_the_last_time(self):
        self.logged([(self.squats, [{"reps": 10}, {"reps": 12}])])
        data = self.client.get(f"{BASE}/exercises/{self.squats.id}").data["data"]
        self.assertEqual(data["pbs"][0]["metric"], "most_reps")
        self.assertEqual(data["pbs"][0]["value"], 12)
        self.assertIsNotNone(data["last"])


class CustomExerciseTests(TrainingTestBase):

    def body(self, **extra):
        body = {"name": "Wall volleys", "category": "passing", "measure": "count_in_time",
                "defaults": {"seconds": 30}}
        body.update(extra)
        return body

    def test_create_patch_delete(self):
        response = self.client.post(f"{BASE}/exercises", self.body(), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        self.assertTrue(data["is_custom"])
        self.assertEqual(data["sport_ids"], [str(self.football.id)])  # the primary sport
        exercise_id = data["id"]

        response = self.client.patch(f"{BASE}/exercises/{exercise_id}",
                                     {"name": "Wall volleys (left)"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["name"], "Wall volleys (left)")

        response = self.client.post(f"{BASE}/exercises/{exercise_id}/delete")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(Exercise.objects.get(id=exercise_id).is_deleted)
        self.assert_error(self.client.get(f"{BASE}/exercises/{exercise_id}"), 404, "not_found")

    def test_bad_fields_are_named(self):
        for body, field in (
            (self.body(name=""), "name"),
            (self.body(category="nope"), "category"),
            (self.body(measure="nope"), "measure"),
            (self.body(defaults={"seconds": -1}), "defaults.seconds"),
            (self.body(youtube_url="https://example.com/v"), "youtube_url"),
        ):
            response = self.client.post(f"{BASE}/exercises", body, format="json")
            self.assertEqual(response.status_code, 400, (body, response.data))
            self.assertEqual(response.data["data"]["code"], "invalid")
            self.assertTrue(
                any(key.startswith(field.split(".")[0]) for key in response.data["data"]["errors"]),
                (field, response.data["data"]["errors"]),
            )

    def test_a_youtube_link_is_kept_as_the_players_own_clip(self):
        response = self.client.post(
            f"{BASE}/exercises",
            self.body(youtube_url="https://youtu.be/dQw4w9WgXcQ?t=1m5s"), format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        media = ExerciseMedia.objects.get(exercise_id=response.data["data"]["id"])
        self.assertEqual(media.youtube_id, "dQw4w9WgXcQ")
        self.assertEqual(media.start_seconds, 65)

    def test_the_ceiling_is_custom_limit(self):
        with patch.object(catalog, "CUSTOM_EXERCISES_CEILING", 1):
            self.assertEqual(
                self.client.post(f"{BASE}/exercises", self.body(), format="json").status_code, 201
            )
            response = self.client.post(f"{BASE}/exercises", self.body(name="Two"), format="json")
        self.assert_error(response, 400, "custom_limit")
        self.assertEqual(response.data["message"], "You can have up to 1 custom exercises.")

    def test_someone_elses_custom_exercise_is_not_found(self):
        other = self.make_player("ben")
        theirs = Exercise(owner=other, name="Theirs", category=self.strength,
                          measure="reps", access=catalog.FREE, is_published=False, default_reps=10)
        theirs.save()
        self.assert_error(self.client.patch(f"{BASE}/exercises/{theirs.id}", {"name": "Mine"},
                                            format="json"), 404, "not_found")
        self.assert_error(self.client.post(f"{BASE}/exercises/{theirs.id}/delete"), 404, "not_found")

    def test_a_library_exercise_cannot_be_edited(self):
        response = self.client.patch(f"{BASE}/exercises/{self.squats.id}", {"name": "Mine"},
                                     format="json")
        self.assertIn(response.status_code, (403, 404))

    def test_the_measure_cannot_change_once_logged(self):
        exercise_id = self.client.post(f"{BASE}/exercises", self.body(), format="json").data["data"]["id"]
        exercise = Exercise.objects.get(id=exercise_id)
        self.logged([(exercise, [{"seconds": 30, "count": 40}])])
        response = self.client.patch(f"{BASE}/exercises/{exercise_id}", {"measure": "reps"},
                                     format="json")
        self.assert_error(response, 400, "invalid", "measure")


class HistoryAndPrefillTests(TrainingTestBase):

    def test_history_is_newest_first_and_windowed(self):
        old = self.today - datetime.timedelta(days=120)
        self.logged([(self.squats, [{"reps": 8}])], local_date=old)
        self.logged([(self.squats, [{"reps": 10}])])

        data = self.client.get(f"{BASE}/exercises/{self.squats.id}/history").data["data"]
        self.assertEqual(len(data["results"]), 2)
        self.assertEqual(data["history_limit"], {"days": None, "hidden_count": 0})

        self.go_live()
        data = self.client.get(f"{BASE}/exercises/{self.squats.id}/history").data["data"]
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["history_limit"], {"days": 90, "hidden_count": 1})

    def test_prefill_gives_the_last_sets_and_the_targets(self):
        self.logged([(self.squats, [{"reps": 11}])])
        response = self.client.get(f"{BASE}/prefill",
                                   {"exercise_ids": f"{self.squats.id},{self.goblet.id}"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["data"]["items"]), 2)

    def test_prefill_refuses_more_than_thirty(self):
        ids = ",".join(str(uuid.uuid4()) for _ in range(31))
        self.assert_error(self.client.get(f"{BASE}/prefill", {"exercise_ids": ids}),
                          400, "invalid", "exercise_ids")
