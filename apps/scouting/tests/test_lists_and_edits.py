"""Lists, editing an entry, moving, removing, and what a downgrade keeps."""

from apps.billing.models import PlanGrant
from apps.scouting.models import Watchlist, WatchlistEntry
from apps.scouting.tests.base import ScoutingTestBase


class ListTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        self.pro()

    def test_create_rename_reorder_delete(self):
        created = self.post(self.scout, "lists", {"name": "  Strikers  "})
        self.assertEqual(created.status_code, 201, created.data)
        data = created.data["data"]
        self.assertEqual(
            (data["name"], data["is_default"], data["count"]), ("Strikers", False, 0)
        )
        default = Watchlist.objects.get(owner=self.scout, is_default=True)
        self.assertEqual(data["order"], default.order + 1)

        renamed = self.patch(self.scout, f"lists/{data['id']}", {"name": "Wingers"})
        self.assertEqual(renamed.status_code, 200, renamed.data)
        self.assertEqual(renamed.data["data"]["name"], "Wingers")

        # The default can be renamed too.
        self.assertEqual(
            self.patch(self.scout, f"lists/{default.id}", {"name": "Main"}).status_code,
            200,
        )

        reordered = self.post(
            self.scout, "lists/reorder", {"ids": [data["id"], str(default.id)]}
        )
        self.assertEqual(reordered.status_code, 200, reordered.data)
        self.assertEqual(
            [row["id"] for row in reordered.data["data"]["lists"]],
            [data["id"], str(default.id)],
        )
        overview = self.get(self.scout, "overview").data["data"]
        self.assertEqual(
            [row["name"] for row in overview["lists"]], ["Wingers", "Main"]
        )

        deleted = self.post(self.scout, f"lists/{data['id']}/delete")
        self.assertEqual(deleted.status_code, 200, deleted.data)
        self.assertFalse(Watchlist.objects.filter(id=data["id"]).exists())

    def test_renaming_to_its_own_name_in_another_case_is_fine(self):
        strikers = self.make_list("Strikers")
        response = self.patch(self.scout, f"lists/{strikers.id}", {"name": "STRIKERS"})
        self.assertEqual(response.status_code, 200, response.data)

    def test_a_duplicate_name_in_any_case_is_invalid(self):
        self.make_list("Strikers")
        for name in ("strikers", "MY WATCHLIST", " my watchlist "):
            response = self.post(self.scout, "lists", {"name": name})
            self.assert_error(response, "invalid", 400, field="name")

        wingers = self.make_list("Wingers", order=2)
        response = self.patch(self.scout, f"lists/{wingers.id}", {"name": "STRIKERS"})
        self.assert_error(response, "invalid", 400, field="name")

    def test_a_name_is_1_to_40_characters(self):
        for name in ("", "   ", "x" * 41, None, 7):
            response = self.post(self.scout, "lists", {"name": name})
            self.assert_error(response, "invalid", 400, field="name")
        self.assertEqual(
            self.post(self.scout, "lists", {"name": "x" * 40}).status_code, 201
        )

    def test_the_51st_list_is_refused(self):
        self.default_list()
        Watchlist.objects.bulk_create([
            Watchlist(owner=self.scout, name=f"List {index}", order=index)
            for index in range(1, 50)
        ])
        response = self.post(self.scout, "lists", {"name": "One too many"})
        self.assert_error(response, "list_limit", 400)
        self.assertEqual(Watchlist.objects.filter(owner=self.scout).count(), 50)

    def test_the_default_list_cannot_be_deleted(self):
        default = self.default_list()
        response = self.post(self.scout, f"lists/{default.id}/delete")
        self.assert_error(response, "cannot_delete_default", 400)
        self.assertTrue(Watchlist.objects.filter(id=default.id).exists())

    def test_deleting_a_list_deletes_its_entries_only(self):
        strikers = self.make_list("Strikers")
        self.entry(self.p1, strikers)
        self.entry(self.p2, strikers)
        kept = self.entry(self.p1)

        response = self.post(self.scout, f"lists/{strikers.id}/delete")

        self.assertEqual(response.data["data"]["deleted_entries"], 2)
        self.assertEqual(list(WatchlistEntry.objects.values_list("id", flat=True)), [kept.id])

    def test_reorder_needs_exactly_the_owners_lists(self):
        default = self.default_list()
        strikers = self.make_list("Strikers")
        theirs = self.make_list("Theirs", owner=self.coach)
        for ids in (
            [str(default.id)],
            [str(default.id), str(default.id)],
            [str(default.id), str(strikers.id), str(theirs.id)],
            [str(default.id), "nope"],
            "not a list",
        ):
            response = self.post(self.scout, "lists/reorder", {"ids": ids})
            self.assert_error(response, "invalid", 400, field="ids")

    def test_another_owners_list_is_not_found(self):
        theirs = self.make_list("Theirs", owner=self.coach)
        self.assert_error(
            self.patch(self.scout, f"lists/{theirs.id}", {"name": "Mine"}), "not_found", 404
        )
        self.assert_error(
            self.post(self.scout, f"lists/{theirs.id}/delete"), "not_found", 404
        )
        self.assertTrue(Watchlist.objects.filter(id=theirs.id, name="Theirs").exists())


class ListsOnFreeTests(ScoutingTestBase):

    def test_every_list_write_needs_pro(self):
        self.free()
        default = self.default_list()
        strikers = self.make_list("Strikers")

        self.assert_needs_pro(self.post(self.scout, "lists", {"name": "New"}))
        self.assert_needs_pro(self.patch(self.scout, f"lists/{strikers.id}", {"name": "X"}))
        self.assert_needs_pro(self.post(self.scout, f"lists/{strikers.id}/delete"))
        self.assert_needs_pro(self.post(
            self.scout, "lists/reorder", {"ids": [str(strikers.id), str(default.id)]}
        ))
        self.assertEqual(
            list(Watchlist.objects.filter(owner=self.scout).values_list("name", flat=True)),
            ["My watchlist", "Strikers"],
        )


class EditTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        self.pro()
        self.row = self.entry(self.p1)

    def test_each_field(self):
        response = self.edit(self.row, {
            "rating": 4, "stage": "trial", "tags": ["Fast"], "note": "  Strong left foot  ",
        })
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(
            (data["rating"], data["stage"], data["tags"], data["note"]),
            (4, "trial", ["Fast"], "Strong left foot"),
        )
        self.row.refresh_from_db()
        self.assertEqual(self.row.rating, 4)

        # A rating can be cleared.
        self.assertIsNone(self.edit(self.row, {"rating": None}).data["data"]["rating"])

    def test_a_partial_edit_leaves_the_rest(self):
        self.edit(self.row, {"rating": 5, "stage": "contacted", "tags": ["Fast"], "note": "N"})
        data = self.edit(self.row, {"rating": 2}).data["data"]
        self.assertEqual(
            (data["rating"], data["stage"], data["tags"], data["note"]),
            (2, "contacted", ["Fast"], "N"),
        )

    def test_rating_is_1_to_5_or_null(self):
        for value in (0, 6, "3", True, 2.5):
            self.assert_error(self.edit(self.row, {"rating": value}), "invalid", 400, field="rating")
        for value in (1, 5):
            self.assertEqual(self.edit(self.row, {"rating": value}).status_code, 200)

    def test_stage_comes_from_the_choices(self):
        self.assert_error(self.edit(self.row, {"stage": "hired"}), "invalid", 400, field="stage")
        for stage in ("watching", "contacted", "trial", "signed", "passed"):
            self.assertEqual(self.edit(self.row, {"stage": stage}).status_code, 200)

    def test_tags_are_trimmed_deduplicated_and_capped(self):
        data = self.edit(self.row, {"tags": ["  Fast ", "fast", "Left foot", "FAST"]}).data
        self.assertEqual(data["data"]["tags"], ["Fast", "Left foot"])

        # Six spellings of five tags is five.
        five = self.edit(self.row, {"tags": ["a", "b", "c", "d", "e", "A"]})
        self.assertEqual(five.data["data"]["tags"], ["a", "b", "c", "d", "e"])

        for tags in (
            ["a", "b", "c", "d", "e", "f"],
            ["x" * 25],
            ["  "],
            [3],
            "Fast",
        ):
            self.assert_error(self.edit(self.row, {"tags": tags}), "invalid", 400, field="tags")
        self.assertEqual(self.edit(self.row, {"tags": ["x" * 24]}).status_code, 200)
        self.assertEqual(self.edit(self.row, {"tags": []}).data["data"]["tags"], [])

    def test_a_note_is_at_most_2000(self):
        self.assertEqual(self.edit(self.row, {"note": "n" * 2000}).status_code, 200)
        self.assert_error(self.edit(self.row, {"note": "n" * 2001}), "invalid", 400, field="note")
        self.assert_error(self.edit(self.row, {"note": 12}), "invalid", 400, field="note")

    def test_another_owners_entry_is_not_found(self):
        theirs = self.entry(self.p2, owner=self.coach)
        self.assert_error(self.edit(theirs, {"rating": 3}), "not_found", 404)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.rating)

    def test_free_cannot_edit(self):
        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)
        self.assert_needs_pro(self.edit(self.row, {"rating": 3, "note": "x"}))
        self.row.refresh_from_db()
        self.assertEqual((self.row.rating, self.row.note), (None, ""))


class MoveTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        self.pro()
        self.strikers = self.make_list("Strikers")
        self.row = self.entry(self.p1)

    def test_move_to_another_list(self):
        response = self.post(
            self.scout, f"entries/{self.row.id}/move", {"list_id": str(self.strikers.id)}
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["list_id"], str(self.strikers.id))
        self.row.refresh_from_db()
        self.assertEqual(self.row.watchlist_id, self.strikers.id)

    def test_already_on_that_list_is_a_conflict(self):
        self.entry(self.p1, self.strikers)
        response = self.post(
            self.scout, f"entries/{self.row.id}/move", {"list_id": str(self.strikers.id)}
        )
        self.assert_error(response, "already_on_list", 409)

    def test_unknown_or_foreign_lists_are_not_found(self):
        theirs = self.make_list("Theirs", owner=self.coach)
        for list_id in (str(theirs.id), "nope"):
            response = self.post(self.scout, f"entries/{self.row.id}/move", {"list_id": list_id})
            self.assert_error(response, "not_found", 404)

    def test_free_cannot_move(self):
        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)
        response = self.post(
            self.scout, f"entries/{self.row.id}/move", {"list_id": str(self.strikers.id)}
        )
        self.assert_needs_pro(response)


class RemoveTests(ScoutingTestBase):

    def test_free_removes_from_any_list(self):
        self.free()
        strikers = self.make_list("Strikers")
        on_default = self.entry(self.p1)
        on_strikers = self.entry(self.p2, strikers)

        for row in (on_default, on_strikers):
            response = self.post(self.scout, f"entries/{row.id}/remove")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["data"], {"id": str(row.id), "removed": True})
        self.assertFalse(WatchlistEntry.objects.exists())

    def test_a_hidden_entry_can_be_removed(self):
        row = self.entry(self.p1)
        self.block(self.p1, self.scout)
        self.assertEqual(self.post(self.scout, f"entries/{row.id}/remove").status_code, 200)
        self.assertFalse(WatchlistEntry.objects.exists())

    def test_another_owners_entry_is_not_found(self):
        theirs = self.entry(self.p1, owner=self.coach)
        self.assert_error(self.post(self.scout, f"entries/{theirs.id}/remove"), "not_found", 404)
        self.assertTrue(WatchlistEntry.objects.filter(id=theirs.id).exists())


class DowngradeTests(ScoutingTestBase):
    """Pro ends: nothing is deleted or hidden; only adding and editing stop."""

    def setUp(self):
        super().setUp()
        self.pro()
        self.strikers = self.make_list("Strikers")
        self.row = self.entry(self.p1, self.strikers)
        self.other = self.entry(self.p2)
        self.edit(self.row, {"rating": 4, "stage": "trial", "tags": ["Fast"], "note": "Watch at the cup"})
        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)

    def test_free_still_reads_everything(self):
        overview = self.get(self.scout, "overview").data["data"]
        self.assertFalse(overview["pro"])
        self.assertEqual(
            [(row["name"], row["count"]) for row in overview["lists"]],
            [("My watchlist", 1), ("Strikers", 1)],
        )
        self.assertEqual(overview["tags"], ["Fast"])

        rows = self.entries(self.strikers).data["data"]["results"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["rating"], rows[0]["stage"], rows[0]["tags"], rows[0]["note"]),
            (4, "trial", ["Fast"], "Watch at the cup"),
        )
        # Every filter works on Free.
        for params in ({"stage": "trial"}, {"tag": "fast"}, {"min_rating": 4}, {"q": "asha"}, {"sort": "rating"}):
            self.assertEqual(self.ids(self.entries(self.strikers, **params)), [str(self.row.id)])

    def test_free_can_remove_but_not_edit_move_compare_or_print(self):
        self.assert_needs_pro(self.edit(self.row, {"rating": 1}))
        self.assert_needs_pro(self.post(
            self.scout, f"entries/{self.other.id}/move", {"list_id": str(self.strikers.id)}
        ))
        self.assert_needs_pro(self.get(
            self.scout, "compare", entry_ids=f"{self.row.id},{self.other.id}"
        ))
        self.assert_needs_pro(self.get(self.scout, f"lists/{self.strikers.id}/report"))
        self.assert_needs_pro(self.add(self.p3, list_id=self.strikers.id))

        self.assertEqual(self.post(self.scout, f"entries/{self.row.id}/remove").status_code, 200)
        self.assertTrue(Watchlist.objects.filter(id=self.strikers.id).exists())
