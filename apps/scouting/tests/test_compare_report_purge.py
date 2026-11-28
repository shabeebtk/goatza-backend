"""Compare, the printable report, and the account purge."""

import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command
from apps.accounts.models import User, UserProfile
from apps.careers.models import CareerEntry
from apps.highlights.models import Highlight
from apps.matches.models import MatchDiarySettings
from apps.organization.models import Organization
from apps.scouting.models import Watchlist, WatchlistEntry
from apps.scouting.tests.base import MEDIA, ScoutingTestBase, child_birthdate
from apps.sports.models import SportAttribute, UserAttributeValue


class CompareTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        self.pro()
        self.a = self.entry(self.p1, rating=4)
        self.b = self.entry(self.p2)
        self.c = self.entry(self.p3)

    def compare(self, *entries, raw=None):
        ids = raw if raw is not None else ",".join(str(entry.id) for entry in entries)
        return self.get(self.scout, "compare", entry_ids=ids)

    def test_two_or_three_of_the_owners_entries_in_the_order_asked(self):
        response = self.compare(self.c, self.a)
        self.assertEqual(response.status_code, 200, response.data)
        results = response.data["data"]["results"]
        self.assertEqual([row["entry"]["id"] for row in results], [str(self.c.id), str(self.a.id)])
        self.assertEqual(
            set(results[0]),
            {"entry", "height_cm", "weight_kg", "attributes", "highlights_count",
             "verified_career_count", "match_summary"},
        )
        self.assertEqual(len(self.compare(self.a, self.b, self.c).data["data"]["results"]), 3)

    def test_anything_else_is_invalid(self):
        theirs = self.entry(self.p1, owner=self.coach)
        hidden = self.entry(self.make_player("hid"))
        self.block(hidden.player, self.scout)
        extra = self.entry(self.make_player("dee"))
        for raw in (
            str(self.a.id),
            f"{self.a.id},{self.a.id}",
            f"{self.a.id},{self.b.id},{self.c.id},{extra.id}",
            f"{self.a.id},not-a-uuid",
            f"{self.a.id},{theirs.id}",
            f"{self.a.id},{hidden.id}",
            "",
        ):
            self.assert_error(self.compare(raw=raw), "invalid", 400, field="entry_ids")

    def test_free_cannot_compare(self):
        from apps.billing.models import PlanGrant

        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)
        self.assert_needs_pro(self.compare(self.a, self.b))

    def test_profile_facts_follow_the_profiles_own_rule(self):
        attribute = SportAttribute.objects.create(
            sport=self.football, name="Weak foot", data_type="number", display_order=1
        )
        kid = self.make_player("kid", "Kiran Kid", birthdate=child_birthdate())
        kid_entry = self.entry(kid)
        for player in (self.p1, kid):
            UserProfile.objects.filter(user=player).update(height_cm=178, weight_kg=70)
            UserAttributeValue.objects.create(
                user=player, sport=self.football, attribute=attribute, value_text="4"
            )

        rows = {
            row["entry"]["player"]["username"]: row
            for row in self.compare(self.a, kid_entry, self.b).data["data"]["results"]
        }
        adult = rows["asha"]
        self.assertEqual((adult["height_cm"], adult["weight_kg"]), (178, 70.0))
        self.assertEqual(
            adult["attributes"], [{"name": "Weak foot", "data_type": "number", "value": "4"}]
        )
        # A minor: everything the public profile withholds stays withheld.
        self.assertIsNone(rows["kid"]["height_cm"])
        self.assertIsNone(rows["kid"]["weight_kg"])
        self.assertIsNone(rows["kid"]["attributes"])
        # No height on file is null, and no attributes logged is an empty list.
        self.assertIsNone(rows["bilal"]["height_cm"])
        self.assertEqual(rows["bilal"]["attributes"], [])

    def test_counts_highlights_and_verified_careers(self):
        for index, deleted in enumerate((False, False, True)):
            Highlight.objects.create(
                user=self.p1, file_url=f"{MEDIA}/h{index}.mp4", public_id=f"h{index}",
                visibility=Highlight.Visibility.RECRUITERS_ONLY, is_deleted=deleted,
            )
        club = Organization.objects.create(name="Old FC", username="oldfc", type="club")
        for status in ("verified", "verified", "pending"):
            CareerEntry.objects.create(
                user=self.p1, organization=club, sport=self.football, title="Player",
                start_date=datetime.date(2019, 1, 1), end_date=datetime.date(2020, 1, 1),
                verification_status=status,
            )
        rows = self.compare(self.a, self.b).data["data"]["results"]
        self.assertEqual((rows[0]["highlights_count"], rows[0]["verified_career_count"]), (2, 2))
        self.assertEqual((rows[1]["highlights_count"], rows[1]["verified_career_count"]), (0, 0))

    def test_the_match_summary_only_when_showcased(self):
        MatchDiarySettings.objects.create(user=self.p1, showcase_summary=True)
        MatchDiarySettings.objects.create(user=self.p2, showcase_summary=False)
        rows = self.compare(self.a, self.b, self.c).data["data"]["results"]
        self.assertEqual(rows[0]["match_summary"]["total_matches"], 0)
        self.assertIn("stats", rows[0]["match_summary"])
        self.assertIsNone(rows[1]["match_summary"])
        self.assertIsNone(rows[2]["match_summary"])


class ReportTests(ScoutingTestBase):

    def setUp(self):
        super().setUp()
        self.pro()
        self.strikers = self.make_list("Strikers")
        now = timezone.now()
        self.a = self.entry(self.p1, self.strikers, rating=2, note="Full note " * 50,
                            added_at=now - datetime.timedelta(hours=3))
        self.b = self.entry(self.p2, self.strikers, rating=5,
                            added_at=now - datetime.timedelta(hours=1))
        self.c = self.entry(self.p3, self.strikers, rating=None,
                            added_at=now - datetime.timedelta(hours=2))

    def report(self, watchlist=None, **params):
        return self.get(self.scout, f"lists/{(watchlist or self.strikers).id}/report", **params)

    def test_the_report(self):
        response = self.report()
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["list"], {"id": str(self.strikers.id), "name": "Strikers"})
        self.assertEqual(data["owner_name"], "Sam Scout")
        self.assertTrue(data["generated_at"])
        self.assertEqual(
            [row["id"] for row in data["entries"]], [str(self.b.id), str(self.c.id), str(self.a.id)]
        )
        self.assertEqual(data["entries"][2]["note"], "Full note " * 50)

    def test_in_the_lists_current_sort(self):
        self.assertEqual(
            [row["id"] for row in self.report(sort="rating").data["data"]["entries"]],
            [str(self.b.id), str(self.a.id), str(self.c.id)],
        )
        self.assertEqual(
            [row["id"] for row in self.report(sort="name").data["data"]["entries"]],
            [str(self.a.id), str(self.b.id), str(self.c.id)],
        )

    def test_hidden_entries_are_left_out_and_it_is_capped(self):
        self.block(self.scout, self.p3)
        self.assertEqual(len(self.report().data["data"]["entries"]), 2)
        with patch("apps.scouting.selectors.watchlist_selectors.REPORT_MAX", 1):
            entries = self.report().data["data"]["entries"]
        self.assertEqual([row["id"] for row in entries], [str(self.b.id)])

    def test_pro_only_and_the_owners_list_only(self):
        theirs = self.make_list("Theirs", owner=self.coach)
        self.assert_error(self.report(theirs), "not_found", 404)

        from apps.billing.models import PlanGrant

        PlanGrant.objects.filter(user=self.scout).delete()
        self.switch(plans_live=True)
        self.assert_needs_pro(self.report())


class PurgeTests(ScoutingTestBase):

    def purge(self, user):
        User.objects.filter(id=user.id).update(
            is_active=False,
            deletion_requested_at=timezone.now() - datetime.timedelta(days=60),
        )
        user.refresh_from_db()
        return Command()._purge(user)

    def test_the_owners_lists_and_entries_go(self):
        strikers = self.make_list("Strikers")
        self.entry(self.p1)
        self.entry(self.p2, strikers)
        kept = self.entry(self.p1, owner=self.coach)

        counts = self.purge(self.scout)

        self.assertEqual(counts["watchlist_entries"], 2)
        self.assertEqual(counts["watchlists"], 2)
        self.assertFalse(Watchlist.objects.filter(owner=self.scout).exists())
        self.assertEqual(list(WatchlistEntry.objects.values_list("id", flat=True)), [kept.id])
        self.assertTrue(Watchlist.objects.filter(owner=self.coach).exists())

    def test_every_entry_about_the_purged_player_goes(self):
        self.entry(self.p1)
        self.entry(self.p1, owner=self.coach)
        kept = self.entry(self.p2)

        counts = self.purge(self.p1)

        self.assertEqual(counts["watchlist_entries"], 2)
        self.assertEqual(counts["watchlists"], 0)
        self.assertEqual(list(WatchlistEntry.objects.values_list("id", flat=True)), [kept.id])
        # The scouts' own lists stay.
        self.assertEqual(Watchlist.objects.count(), 2)
