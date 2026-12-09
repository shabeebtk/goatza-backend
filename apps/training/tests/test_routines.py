from unittest.mock import patch

from apps.billing.catalog import FeatureKey
from apps.training import catalog
from apps.training.models import Exercise, RoutineItem, TrainingRoutine
from apps.training.tests.base import BASE, TrainingTestBase


class RoutineTestBase(TrainingTestBase):

    def body(self, name="Leg day", items=None, **extra):
        body = {"name": name, "items": items if items is not None else [
            {"exercise_id": str(self.squats.id), "sets": 3, "reps": 12},
            {"exercise_id": str(self.sprint.id), "sets": 4},
        ]}
        body.update(extra)
        return body

    def create(self, **kwargs):
        return self.client.post(f"{BASE}/routines", self.body(**kwargs), format="json")


class RoutineCrudTests(RoutineTestBase):

    def test_create_fills_missing_targets_from_the_exercise(self):
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        self.assertFalse(data["is_official"])
        self.assertEqual([item["exercise"]["name"] for item in data["items"]], ["Squats", "Sprint"])
        sprint = data["items"][1]
        self.assertEqual(sprint["distance_m"], 20)  # the drill's default
        self.assertEqual(sprint["sets"], 4)

    def test_bad_items_name_their_field(self):
        cases = (
            ([], "items"),
            ([{"exercise_id": "nope"}], "items[0].exercise_id"),
            ([{"exercise_id": str(self.squats.id), "sets": 0}], "items[0].sets"),
            ([{"exercise_id": str(self.squats.id), "reps": 0}], "items[0].reps"),
        )
        for items, field in cases:
            response = self.create(items=items)
            self.assert_error(response, 400, "invalid", field)

    def test_another_players_custom_exercise_is_not_available(self):
        other = self.make_player("ben")
        theirs = Exercise(owner=other, name="Theirs", category=self.strength,
                          measure="reps", access=catalog.FREE, is_published=False, default_reps=10)
        theirs.save()
        response = self.create(items=[{"exercise_id": str(theirs.id)}])
        self.assert_error(response, 400, "invalid", "items[0].exercise_id")

    def test_patch_replaces_items_and_delete_is_hard(self):
        routine_id = self.create().data["data"]["id"]
        response = self.client.patch(
            f"{BASE}/routines/{routine_id}",
            {"name": "Legs", "items": [{"exercise_id": str(self.goblet.id), "reps": 8}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["name"], "Legs")
        self.assertEqual(RoutineItem.objects.filter(routine_id=routine_id).count(), 1)

        self.assertEqual(self.client.post(f"{BASE}/routines/{routine_id}/delete").status_code, 200)
        self.assertFalse(TrainingRoutine.objects.filter(id=routine_id).exists())

    def test_someone_elses_routine_is_not_found(self):
        routine_id = self.create().data["data"]["id"]
        self.auth(self.make_player("ben"))
        self.assert_error(self.client.get(f"{BASE}/routines/{routine_id}"), 404, "not_found")
        self.assert_error(self.client.patch(f"{BASE}/routines/{routine_id}", {"name": "x"},
                                            format="json"), 404, "not_found")
        self.assert_error(self.client.post(f"{BASE}/routines/{routine_id}/delete"), 404, "not_found")

    def test_lists(self):
        self.create()
        official = self.official_routine("basics", "Basics", [self.toe_taps], sports=[self.football])
        mine = self.client.get(f"{BASE}/routines").data["data"]["results"]
        self.assertEqual([row["name"] for row in mine], ["Leg day"])
        listed = self.client.get(f"{BASE}/routines", {"scope": "official"}).data["data"]["results"]
        self.assertEqual([row["id"] for row in listed], [str(official.id)])
        self.assert_error(self.client.get(f"{BASE}/routines", {"scope": "theirs"}),
                          400, "invalid", "scope")


class RoutineLimitTests(RoutineTestBase):

    def test_plans_off_means_no_plan_limit(self):
        for index in range(4):
            self.assertEqual(self.create(name=f"R{index}").status_code, 201)

    def test_free_allows_three_then_the_plan_says_no(self):
        self.go_live()
        for index in range(3):
            self.assertEqual(self.create(name=f"R{index}").status_code, 201)
        response = self.create(name="R3")
        self.assert_plan_limit(response, str(FeatureKey.PERSON_TRAINING_ROUTINES), limit=3, used=3,
                               plan="player_free", upgrade="player_pro")

        # copying also adds one
        official = self.official_routine("basics", "Basics", [self.squats])
        self.assertEqual(self.client.post(f"{BASE}/routines/{official.id}/copy").status_code, 403)

        # a downgrade deletes nothing; editing is never checked
        routine = TrainingRoutine.objects.filter(owner=self.player).first()
        response = self.client.patch(f"{BASE}/routines/{routine.id}", {"name": "Still mine"},
                                     format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_the_ceiling_is_routine_limit(self):
        with patch.object(catalog, "ROUTINES_CEILING", 2):
            self.create(name="Alpha")
            self.create(name="Bravo")
            response = self.create(name="Charlie")
        self.assert_error(response, 400, "routine_limit")
        self.assertEqual(response.data["message"], "You can have up to 2 routines.")


class ProLibraryTests(RoutineTestBase):

    def test_adding_a_pro_drill_needs_pro_but_one_already_there_stays(self):
        routine_id = self.create(items=[{"exercise_id": str(self.pro_drill.id)}]).data["data"]["id"]

        self.go_live()
        response = self.create(name="Again", items=[{"exercise_id": str(self.pro_drill.id)}])
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["data"]["code"], "plan_required")

        # the Pro drill already in the routine stays editable
        response = self.client.patch(
            f"{BASE}/routines/{routine_id}",
            {"items": [{"exercise_id": str(self.pro_drill.id), "reps": 15},
                       {"exercise_id": str(self.squats.id)}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_copying_an_official_pro_routine_needs_pro(self):
        official = self.official_routine("pro-routine", "Pro routine", [self.pro_drill],
                                         access=catalog.PRO, sports=[self.football])
        self.go_live()
        response = self.client.post(f"{BASE}/routines/{official.id}/copy")
        self.assertEqual(response.data["data"]["code"], "plan_required")
        self.grant(self.player, "player_pro")
        response = self.client.post(f"{BASE}/routines/{official.id}/copy")
        self.assertEqual(response.status_code, 201, response.data)


class CopyTests(RoutineTestBase):

    def test_copy_an_official_routine_keeps_its_name(self):
        official = self.official_routine("basics", "Basics", [self.squats, self.toe_taps],
                                         sports=[self.football])
        response = self.client.post(f"{BASE}/routines/{official.id}/copy")
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data["data"]
        self.assertEqual(data["name"], "Basics")
        self.assertFalse(data["is_official"])
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(TrainingRoutine.objects.get(id=data["id"]).copied_from_id, official.id)

    def test_copy_your_own_adds_copy(self):
        routine_id = self.create().data["data"]["id"]
        response = self.client.post(f"{BASE}/routines/{routine_id}/copy")
        self.assertEqual(response.data["data"]["name"], "Leg day (copy)")

    def test_an_unpublished_official_routine_is_not_found(self):
        official = self.official_routine("hidden", "Hidden", [self.squats])
        TrainingRoutine.objects.filter(pk=official.pk).update(is_published=False)
        self.assert_error(self.client.post(f"{BASE}/routines/{official.id}/copy"), 404, "not_found")
