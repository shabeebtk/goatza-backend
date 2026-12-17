"""Reading who viewed your profile: the numbers, the list, anonymising,
paging, the lock, the org refusal, the settings, and retention."""

import json
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import User
from apps.moderation.models import Block
from apps.organization.models import Organization
from apps.profileviews.days import view_day
from apps.profileviews.models import ProfileView, ProfileViewSettings, ViewerKind
from apps.profileviews.services.retention_service import purge_old_views
from apps.profileviews.tests.base import (
    LIST_URL,
    SETTINGS_URL,
    SUMMARY_URL,
    ProfileViewTestBase,
)
from apps.squads.tests.base import make_user


class SummaryAndWindowTests(ProfileViewTestBase):
    """The Free part: numbers for 7 / 30 / 90 days."""

    def setUp(self):
        super().setUp()
        today = view_day()
        self.today = today
        p1 = self.p1
        self.view(p1, user=self.coach, kind=ViewerKind.COACH, place="Kerala")
        self.view(p1, user=self.coach, kind=ViewerKind.COACH, place="Kerala",
                  day=today - timedelta(days=1))
        self.view(p1, user=self.scout, kind=ViewerKind.SCOUT, place="Goa")
        self.view(p1, user=self.owner, org=self.org, kind=ViewerKind.ACADEMY,
                  place="Kerala")
        self.view(p1, user=self.staff, kind=ViewerKind.OTHER)
        self.view(p1, user=self.p2, kind=ViewerKind.PLAYER,
                  day=today - timedelta(days=40))
        self.as_person(p1)

    def test_seven_days(self):
        response = self.client.get(LIST_URL, {"days": 7})
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertEqual(data["days"], 7)
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["unique_viewers"], 4)
        self.assertEqual(data["by_kind"], {
            "clubs": 1, "coaches": 2, "scouts": 1, "players": 0, "others": 1,
        })
        self.assertEqual(data["top_places"], [
            {"place": "Kerala", "count": 3}, {"place": "Goa", "count": 1},
        ])
        trend = data["trend"]
        self.assertEqual(len(trend), 7)
        self.assertEqual(trend[-1], {"date": self.today.isoformat(), "count": 4})
        self.assertEqual(trend[-2]["count"], 1)
        self.assertEqual(sum(row["count"] for row in trend), 5)

    def test_thirty_and_ninety_days(self):
        thirty = self.client.get(LIST_URL, {"days": 30}).data["data"]
        self.assertEqual((thirty["total"], len(thirty["trend"])), (5, 30))

        ninety = self.client.get(LIST_URL).data["data"]
        self.assertEqual(ninety["days"], 90)
        self.assertEqual(ninety["total"], 6)
        self.assertEqual(ninety["by_kind"]["players"], 1)
        self.assertEqual(len(ninety["trend"]), 90)

    def test_an_invalid_window_is_400(self):
        for bad in ("14", "abc", "0"):
            response = self.client.get(LIST_URL, {"days": bad})
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(response.data["data"]["code"], "invalid_days")

    def test_the_summary_entry(self):
        response = self.client.get(SUMMARY_URL)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {
            "last_7_days": 5, "last_90_days": 6, "clubs_90_days": 1,
            "locked": True,
        })

    def test_locked_returns_no_results_but_the_numbers(self):
        data = self.client.get(LIST_URL).data["data"]
        self.assertTrue(data["locked"])
        self.assertEqual(data["results"], [])
        self.assertIsNone(data["next_cursor"])
        self.assertEqual(data["total"], 6)

    def test_pro_by_grant_returns_results(self):
        self.pro(self.p1)
        self.as_person(self.p1)
        data = self.client.get(LIST_URL).data["data"]
        self.assertFalse(data["locked"])
        self.assertEqual(len(data["results"]), 5)
        self.assertFalse(self.client.get(SUMMARY_URL).data["data"]["locked"])

    def test_inactive_and_blocked_viewers_are_dropped(self):
        User.objects.filter(pk=self.staff.pk).update(is_active=False)
        Block.objects.create(blocker_user=self.scout, blocked_user=self.p1)
        data = self.client.get(LIST_URL, {"days": 7}).data["data"]
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["by_kind"]["scouts"], 0)
        self.assertEqual(data["by_kind"]["others"], 0)

    def test_a_suspended_org_is_dropped(self):
        Organization.objects.filter(pk=self.org.pk).update(is_suspended=True)
        data = self.client.get(LIST_URL, {"days": 7}).data["data"]
        self.assertEqual(data["by_kind"]["clubs"], 0)


class ViewerListTests(ProfileViewTestBase):
    """The Pro part: who, named or anonymised."""

    def setUp(self):
        super().setUp()
        self.pro(self.p1)
        self.as_person(self.p1)

    def results(self, **params):
        response = self.client.get(LIST_URL, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]["results"]

    def by_kind(self, results):
        return {item["kind"]: item for item in results}

    def assert_anonymised(self, item, label):
        self.assertTrue(item["is_private"])
        for key in ("name", "username", "avatar", "target_type", "subtitle"):
            self.assertIsNone(item[key], key)
        self.assertEqual(item["label"], label)

    def test_a_named_person_and_a_named_org(self):
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH, place="Kerala")
        self.view(self.p1, user=self.owner, org=self.org,
                  kind=ViewerKind.ACADEMY, place="Kerala")

        items = self.by_kind(self.results())
        coach = items[ViewerKind.COACH]
        self.assertFalse(coach["is_private"])
        self.assertEqual(coach["name"], "Cora Coach")
        self.assertEqual(coach["username"], self.coach.username)
        self.assertEqual(coach["target_type"], "user")
        self.assertEqual(coach["place"], "Kerala")
        self.assertEqual(coach["views"], 1)

        academy = items[ViewerKind.ACADEMY]
        self.assertEqual(academy["name"], "Bright Academy")
        self.assertEqual(academy["target_type"], "organization")
        self.assertEqual(academy["username"], self.org.username)

    def test_private_and_named_visits_stay_apart(self):
        today = view_day()
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH,
                  place="Kerala", day=today - timedelta(days=2))
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH,
                  place="Kerala", day=today - timedelta(days=1))
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH,
                  place="Kerala", private=True)

        results = self.results()
        self.assertEqual(len(results), 2)
        private, named = results
        self.assert_anonymised(private, "A coach from Kerala")
        self.assertEqual(private["views"], 1)
        self.assertEqual(named["name"], "Cora Coach")
        self.assertEqual(named["views"], 2)
        self.assertNotIn(str(self.coach.pk), json.dumps(private, default=str))

    def test_a_minor_viewer_is_anonymised_then_or_now(self):
        self.view(self.p1, user=self.p2, kind=ViewerKind.PLAYER, minor=True)
        self.make_minor(self.p3)
        self.view(self.p1, user=self.p3, kind=ViewerKind.PLAYER, place="Goa")

        results = self.results()
        self.assertEqual(len(results), 2)
        labels = sorted(item["label"] for item in results)
        self.assertEqual(labels, ["A player from Goa", "A player on Goatza"])
        for item in results:
            self.assert_anonymised(item, item["label"])

    def test_a_minors_profile_hides_people_but_names_orgs(self):
        self.make_minor(self.p1)
        # A fresh row, as a real request would load: the fixture's instance
        # still holds the adult birthdate it was created with.
        self.as_person(User.objects.get(pk=self.p1.pk))
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH, place="Kerala")
        self.view(self.p1, user=self.owner, org=self.org,
                  kind=ViewerKind.ACADEMY, place="Kerala")

        items = self.by_kind(self.results())
        self.assert_anonymised(items[ViewerKind.COACH], "A coach from Kerala")
        self.assertFalse(items[ViewerKind.ACADEMY]["is_private"])
        self.assertEqual(items[ViewerKind.ACADEMY]["name"], "Bright Academy")

    def test_inactive_and_blocked_viewers_are_dropped(self):
        self.view(self.p1, user=self.coach, kind=ViewerKind.COACH)
        self.view(self.p1, user=self.scout, kind=ViewerKind.SCOUT)
        self.view(self.p1, user=self.p2, kind=ViewerKind.PLAYER)
        User.objects.filter(pk=self.p2.pk).update(is_active=False)
        Block.objects.create(blocker_user=self.p1, blocked_user=self.scout)

        results = self.results()
        self.assertEqual([item["kind"] for item in results], [ViewerKind.COACH])

    def test_cursor_paging_covers_every_viewer_once(self):
        viewers = [
            make_user(f"pager{index:02d}", f"Pager {index}") for index in range(25)
        ]
        for viewer in viewers:
            self.view(self.p1, user=viewer, kind=ViewerKind.PLAYER)

        first = self.client.get(LIST_URL).data["data"]
        self.assertEqual(len(first["results"]), 20)
        self.assertIsNotNone(first["next_cursor"])

        second = self.client.get(LIST_URL, {"cursor": first["next_cursor"]}).data["data"]
        self.assertEqual(set(second), {"results", "next_cursor"})
        self.assertEqual(len(second["results"]), 5)
        self.assertIsNone(second["next_cursor"])

        names = [item["username"] for item in first["results"] + second["results"]]
        self.assertEqual(len(names), 25)
        self.assertEqual(set(names), {viewer.username for viewer in viewers})

    def test_a_bad_cursor_is_400(self):
        response = self.client.get(LIST_URL, {"cursor": "not-a-cursor"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid_cursor")


class OrgActorAndSettingsTests(ProfileViewTestBase):

    def org_call(self, method, url, data=None):
        headers = self._org_headers(self.owner)
        if method == "get":
            return self.client.get(url, **headers)
        return getattr(self.client, method)(url, data or {}, format="json", **headers)

    def test_an_org_actor_is_refused_everywhere_but_record(self):
        for method, url, data in (
            ("get", SUMMARY_URL, None),
            ("get", LIST_URL, None),
            ("get", SETTINGS_URL, None),
            ("patch", SETTINGS_URL, {"private_browsing": True}),
        ):
            response = self.org_call(method, url, data)
            self.assertEqual(response.status_code, 403, url)
            self.assertEqual(response.data["data"]["code"], "switch_to_personal")

        response = self.org_call(
            "post", "/profile-views/record", {"username": self.p1.username}
        )
        self.assertEqual(response.status_code, 200)

    def test_the_settings_answer_false_and_a_patch_changes_nothing(self):
        # Private browsing was removed on 16 Dec 2026: PATCH is kept for an
        # old client build (it still validates, stores and echoes), but GET
        # answers false whatever is stored, because new views are named.
        self.as_person(self.coach)
        self.assertEqual(
            self.client.get(SETTINGS_URL).data["data"], {"private_browsing": False}
        )
        response = self.client.patch(
            SETTINGS_URL, {"private_browsing": True}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], {"private_browsing": True})
        self.assertTrue(
            ProfileViewSettings.objects.get(user=self.coach).private_browsing
        )
        self.assertEqual(
            self.client.get(SETTINGS_URL).data["data"], {"private_browsing": False}
        )

        response = self.client.patch(
            SETTINGS_URL, {"private_browsing": "yes"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["data"]["code"], "invalid")

    def test_the_list_also_answers_with_a_trailing_slash(self):
        self.as_person(self.p1)
        self.assertEqual(self.client.get("/profile-views/").status_code, 200)
        self.assertEqual(self.client.get("/profile-views").status_code, 200)


class RetentionTests(ProfileViewTestBase):

    def test_the_purge_removes_only_rows_past_retention(self):
        old = self.view(self.p1, user=self.coach, kind=ViewerKind.COACH,
                        day=view_day() - timedelta(days=91))
        recent = self.view(self.p1, user=self.scout, kind=ViewerKind.SCOUT,
                           day=view_day() - timedelta(days=80))
        ProfileView.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=91)
        )
        ProfileView.objects.filter(pk=recent.pk).update(
            created_at=timezone.now() - timedelta(days=80)
        )

        self.assertEqual(purge_old_views(), 1)
        self.assertFalse(ProfileView.objects.filter(pk=old.pk).exists())
        self.assertTrue(ProfileView.objects.filter(pk=recent.pk).exists())

        call_command("purge_profile_views", stdout=StringIO())
        self.assertTrue(ProfileView.objects.filter(pk=recent.pk).exists())

    def test_the_account_purge_deletes_the_users_rows(self):
        received = self.view(self.p1, user=self.coach, kind=ViewerKind.COACH)
        made = self.view(self.p2, user=self.p1, kind=ViewerKind.PLAYER)
        as_club = self.view(self.p2, user=self.owner, org=self.org,
                            kind=ViewerKind.ACADEMY)
        other = self.view(self.p2, user=self.coach, kind=ViewerKind.COACH)
        ProfileViewSettings.objects.create(user=self.p1, private_browsing=True)
        User.objects.filter(pk=self.p1.pk).update(
            is_active=False,
            deletion_requested_at=timezone.now() - timedelta(days=60),
        )

        with patch.dict(os.environ, {"ACCOUNT_PURGE_AFTER_DAYS": "30"}):
            call_command("purge_deleted_accounts", stdout=StringIO())

        remaining = set(ProfileView.objects.values_list("pk", flat=True))
        self.assertNotIn(received.pk, remaining)
        self.assertNotIn(made.pk, remaining)
        self.assertIn(as_club.pk, remaining)
        self.assertIn(other.pk, remaining)
        self.assertFalse(ProfileViewSettings.objects.filter(user=self.p1).exists())
