"""The overview, a list's entries (filters, sorts, paging, hiding), the entry
payload, the query count, and the Watch button's read."""

import datetime
import json

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User, UserProfile
from apps.scouting.models import WatchlistEntry
from apps.scouting.tests.base import ScoutingTestBase, child_birthdate

ENTRY_KEYS = {
    "id", "list_id", "added_at", "updated_at", "rating", "stage", "tags", "note",
    "player",
}
PLAYER_KEYS = {
    "id", "username", "name", "profile_photo", "headline", "role", "city",
    "primary_sport", "primary_position", "age_group", "is_pro",
}


class OverviewTests(ScoutingTestBase):

    def test_a_first_read_creates_the_default_list(self):
        data = self.get(self.scout, "overview").data["data"]
        self.assertEqual(len(data["lists"]), 1)
        self.assertEqual(data["lists"][0]["name"], "My watchlist")
        self.assertTrue(data["lists"][0]["is_default"])
        self.assertEqual(data["total_players"], 0)
        self.assertEqual(
            data["stages"],
            [
                {"key": "watching", "label": "Watching"},
                {"key": "contacted", "label": "Contacted"},
                {"key": "trial", "label": "Trial"},
                {"key": "signed", "label": "Signed"},
                {"key": "passed", "label": "Passed"},
            ],
        )
        self.assertEqual(data["tags"], [])

    def test_counts_limit_and_pro(self):
        strikers = self.make_list("Strikers")
        self.entry(self.p1)
        self.entry(self.p2, strikers)
        self.entry(self.p1, strikers)

        plans_off = self.get(self.scout, "overview").data["data"]
        self.assertEqual(plans_off["limit"], 25)
        self.assertFalse(plans_off["pro"])
        self.assertEqual(plans_off["total_players"], 3)
        self.assertEqual(
            [(row["name"], row["count"]) for row in plans_off["lists"]],
            [("My watchlist", 1), ("Strikers", 2)],
        )

        self.free()
        self.assertEqual(self.get(self.scout, "overview").data["data"]["limit"], 25)

        self.grant(self.scout, "player_pro")
        pro = self.get(self.scout, "overview").data["data"]
        self.assertIsNone(pro["limit"])
        self.assertTrue(pro["pro"])

    def test_tags_most_used_first_case_insensitively(self):
        players = self.many_players(4)
        self.entry(players[0], tags=["Fast", "Tall"])
        self.entry(players[1], tags=["fast"])
        self.entry(players[2], tags=["FAST", "Left foot", "Tall"])
        self.entry(players[3], tags=["Agile"])
        tags = self.get(self.scout, "overview").data["data"]["tags"]
        self.assertEqual([tag.lower() for tag in tags], ["fast", "tall", "agile", "left foot"])

    def test_tags_are_capped_at_30(self):
        players = self.many_players(7)
        for index, player in enumerate(players):
            self.entry(player, tags=[f"t{index}{n}" for n in range(5)])
        self.assertEqual(len(self.get(self.scout, "overview").data["data"]["tags"]), 30)

    def test_hidden_entries_are_not_counted(self):
        self.entry(self.p1)
        self.entry(self.p2)
        self.block(self.p2, self.scout)
        data = self.get(self.scout, "overview").data["data"]
        self.assertEqual(data["total_players"], 1)
        self.assertEqual(data["lists"][0]["count"], 1)


class EntriesReadTests(ScoutingTestBase):

    def test_filters(self):
        fast = self.entry(self.p1, stage="trial", rating=5, tags=["Fast", "Left foot"])
        slow = self.entry(self.p2, stage="watching", rating=2, tags=["fast"])
        none = self.entry(self.p3, stage="trial", rating=None, tags=[])

        def ids(**params):
            return set(self.ids(self.entries(**params)))

        self.assertEqual(ids(stage="trial"), {str(fast.id), str(none.id)})
        self.assertEqual(ids(tag="FAST"), {str(fast.id), str(slow.id)})
        self.assertEqual(ids(tag="left foot"), {str(fast.id)})
        self.assertEqual(ids(min_rating=3), {str(fast.id)})
        self.assertEqual(ids(min_rating=2), {str(fast.id), str(slow.id)})
        self.assertEqual(ids(q="bilal"), {str(slow.id)})
        self.assertEqual(ids(q="CHEN PLAY"), {str(none.id)})
        self.assertEqual(ids(stage="trial", min_rating=1), {str(fast.id)})

    def test_bad_filters_are_invalid(self):
        for params, field in (
            ({"stage": "hired"}, "stage"),
            ({"min_rating": "6"}, "min_rating"),
            ({"min_rating": "x"}, "min_rating"),
            ({"sort": "age"}, "sort"),
            ({"cursor": "garbage"}, "cursor"),
            ({"tag": "x" * 25}, "tag"),
        ):
            self.assert_error(self.entries(**params), "invalid", 400, field=field)

    def test_another_owners_list_is_not_found(self):
        theirs = self.make_list("Theirs", owner=self.coach)
        self.assert_error(self.get(self.scout, f"lists/{theirs.id}/entries"), "not_found", 404)

    def test_sorts(self):
        now = timezone.now()
        a = self.entry(self.p1, rating=3, added_at=now - datetime.timedelta(hours=3))
        b = self.entry(self.p2, rating=None, added_at=now - datetime.timedelta(hours=1))
        c = self.entry(self.p3, rating=5, added_at=now - datetime.timedelta(hours=2))

        self.assertEqual(self.ids(self.entries()), [str(b.id), str(c.id), str(a.id)])
        self.assertEqual(
            self.ids(self.entries(sort="rating")), [str(c.id), str(a.id), str(b.id)]
        )
        # Asha, Bilal, Chen.
        self.assertEqual(
            self.ids(self.entries(sort="name")), [str(a.id), str(b.id), str(c.id)]
        )

    def _walk(self, sort):
        seen, cursor, pages = [], None, 0
        while True:
            params = {"sort": sort}
            if cursor:
                params["cursor"] = cursor
            data = self.entries(**params).data["data"]
            self.assertLessEqual(len(data["results"]), 20)
            seen += data["results"]
            cursor = data["next_cursor"]
            pages += 1
            if not cursor:
                return seen, pages

    def test_cursor_paging_never_repeats_or_skips(self):
        # Shared names, shared ratings and shared added_at moments, so every
        # sort has ties for the cursor to break.
        names = [f"Zed {index // 3:02d}" for index in range(45)]
        players = self.many_players(45, names=names)
        moment = timezone.now() - datetime.timedelta(days=1)
        rows = WatchlistEntry.objects.bulk_create([
            WatchlistEntry(
                watchlist=self.default_list(), owner=self.scout, player=player,
                rating=(None if index % 4 == 0 else (index % 5) + 1),
                added_at=moment + datetime.timedelta(minutes=index // 2),
            )
            for index, player in enumerate(players)
        ])
        every = {str(row.id) for row in rows}

        for sort in ("added", "rating", "name"):
            seen, pages = self._walk(sort)
            ids = [row["id"] for row in seen]
            self.assertEqual(pages, 3, sort)
            self.assertEqual(len(ids), len(set(ids)), sort)
            self.assertEqual(set(ids), every, sort)

            if sort == "added":
                keys = [(row["added_at"], row["id"]) for row in seen]
                self.assertEqual(keys, sorted(keys, reverse=True))
            if sort == "rating":
                ratings = [row["rating"] for row in seen]
                rated = [value for value in ratings if value is not None]
                self.assertEqual(rated, sorted(rated, reverse=True))
                self.assertEqual(ratings[len(rated):], [None] * (len(ratings) - len(rated)))
            if sort == "name":
                names_seen = [row["player"]["name"].lower() for row in seen]
                self.assertEqual(names_seen, sorted(names_seen))

    def test_a_cursor_from_another_sort_is_invalid(self):
        self.bulk_entries(self.many_players(25))
        cursor = self.entries().data["data"]["next_cursor"]
        self.assertTrue(cursor)
        self.assert_error(self.entries(sort="name", cursor=cursor), "invalid", 400, field="cursor")

    def test_hidden_players_are_left_out_now(self):
        inactive = self.make_player("ina")
        leaving = self.make_player("leo")
        i_blocked = self.make_player("ivy")
        blocked_me = self.make_player("bo")
        shown = self.entry(self.p1)
        for player in (inactive, leaving, i_blocked, blocked_me):
            self.entry(player)
        User.objects.filter(id=inactive.id).update(is_active=False)
        User.objects.filter(id=leaving.id).update(deletion_requested_at=timezone.now())
        self.block(self.scout, i_blocked)
        self.block(blocked_me, self.scout)

        self.assertEqual(self.ids(self.entries()), [str(shown.id)])

        # A lifted block brings the entry back: it was hidden, never deleted.
        self.unblock(self.scout, i_blocked)
        self.assertEqual(len(self.ids(self.entries())), 2)

    def test_the_entry_payload(self):
        child = self.make_player("kid", "Kiran Kid", birthdate=child_birthdate())
        no_sport = self.make_player("nosport", "Nora None", sport=False)
        self.entry(child, tags=["Quick"], note="Bright")
        self.entry(no_sport)
        self.entry(self.p1)

        response = self.entries()
        rows = {row["player"]["username"]: row for row in response.data["data"]["results"]}

        for row in rows.values():
            self.assertEqual(set(row), ENTRY_KEYS)
            self.assertEqual(set(row["player"]), PLAYER_KEYS)

        kid = rows["kid"]
        self.assertEqual(kid["player"]["name"], "Kiran Kid")
        self.assertEqual(kid["player"]["age_group"], "U14")
        self.assertEqual(kid["player"]["primary_sport"], "Football")
        self.assertEqual(kid["player"]["primary_position"], "Midfielder")
        self.assertEqual(kid["player"]["city"], "Kochi")
        self.assertEqual(kid["player"]["role"], "player")
        self.assertEqual((kid["tags"], kid["note"]), (["Quick"], "Bright"))
        self.assertEqual(rows["asha"]["player"]["age_group"], "Senior")
        self.assertIsNone(rows["nosport"]["player"]["primary_sport"])
        self.assertIsNone(rows["nosport"]["player"]["primary_position"])

        # No birthdate, and no age, anywhere on the wire.
        body = json.dumps(response.data)
        self.assertNotIn(child.profile.birthdate.isoformat(), body)
        self.assertNotIn("birthdate", body)
        self.assertNotIn('"age"', body)

    def test_the_query_count_per_page_is_constant(self):
        players = self.many_players(30)
        self.bulk_entries(players[:10])
        self.entries()  # warm the per-request caches

        with CaptureQueriesContext(connection) as ten:
            response = self.entries()
        self.assertEqual(len(response.data["data"]["results"]), 10)

        self.bulk_entries(players[10:])
        self.entries()
        with CaptureQueriesContext(connection) as thirty:
            response = self.entries()
        self.assertEqual(len(response.data["data"]["results"]), 20)

        self.assertEqual(len(ten), len(thirty), [q["sql"] for q in thirty.captured_queries])


class PlayerListsTests(ScoutingTestBase):

    def test_the_lists_a_player_is_on(self):
        self.pro()
        strikers = self.make_list("Strikers")
        on_default = self.entry(self.p1)
        on_strikers = self.entry(self.p1, strikers)

        data = self.get(self.scout, f"players/{self.p1.username}").data["data"]
        self.assertEqual(
            data["on_lists"],
            [
                {"list_id": str(self.default_list().id), "list_name": "My watchlist",
                 "entry_id": str(on_default.id)},
                {"list_id": str(strikers.id), "list_name": "Strikers",
                 "entry_id": str(on_strikers.id)},
            ],
        )

    def test_on_none_is_an_empty_list(self):
        response = self.get(self.scout, f"players/{self.p2.username}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"], {"on_lists": []})

    def test_a_player_who_is_not_visible_is_404(self):
        self.entry(self.p3)
        self.block(self.p3, self.scout)
        for username in (self.p3.username, self.scout.username, self.coach.username, "ghost"):
            self.assert_error(self.get(self.scout, f"players/{username}"), "not_found", 404)

    def test_another_owners_lists_are_not_shown(self):
        self.entry(self.p1, owner=self.coach)
        data = self.get(self.scout, f"players/{self.p1.username}").data["data"]
        self.assertEqual(data["on_lists"], [])
