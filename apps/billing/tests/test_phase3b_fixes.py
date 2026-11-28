"""
Pro Phase 3B fixes.

0008 names ``person.cv_designs`` "CV designs" on /pricing, with "Classic" /
"3 designs" in its cells ("Save as PDF" is free and never gated), changing
only what nobody edited.

Usage meters follow the person's role: ``used_by`` answers None for a person
feature the role can't use, so Billing draws no meter for it. The limit checks
count inside their own services and still refuse at their numbers.
"""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps as django_apps
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.billing.catalog import FeatureKey as K
from apps.billing.entitlements import PERSON, Account, account_for_user
from apps.billing.models import Feature, PlanFeature
from apps.billing.tests.base import BillingTestBase, PlansMixin
from apps.billing.usage import used_by
from apps.highlights.models import Highlight
from apps.scouting.models import WatchlistEntry
from apps.scouting.services.access import ensure_default_list
from apps.scouting.tests.base import PLAN_LIMIT_MESSAGE, ScoutingTestBase
from apps.squads.tests.base import make_user

PUBLIC = "/public/billing/plans"
ENTITLEMENTS = "/billing/entitlements"
KEY = str(K.PERSON_CV_DESIGNS)
OLD_NAME = "CV designs + PDF"
NEW_NAME = "CV designs"
MIGRATION = "apps.billing.migrations.0008_cv_designs_pricing_name"


def cv_name():
    return Feature.objects.get(key=KEY).name


def cv_displays():
    return dict(
        PlanFeature.objects.filter(feature__key=KEY)
        .values_list("plan__key", "display")
    )


class CVDesignsNameTests(PlansMixin, APITestCase):

    def module(self):
        return import_module(MIGRATION)

    def public_cv_cells(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(PUBLIC)
        self.assertEqual(response.status_code, 200, response.data)
        free, pro = response.data["data"]["plans"]["person"]

        def row(plan):
            return next(r for r in plan["features"] if r["key"] == KEY)

        return row(free), row(pro)

    def as_seeded_before(self):
        """The row as an older database has it: old name, blank cells."""
        Feature.objects.filter(key=KEY).update(name=OLD_NAME)
        PlanFeature.objects.filter(feature__key=KEY).update(display="")

    def _run(self, function):
        """The migration's own function, as migrate calls it."""
        with patch("apps.billing.signals.enqueue") as enqueue, \
                self.captureOnCommitCallbacks(execute=True):
            changed = function(django_apps, None)
        # Words decide no entitlement: the cache is cleared, no badge sync.
        enqueue.assert_not_called()
        return changed

    def run_forward(self):
        return self._run(self.module().rename)

    def run_backward(self):
        return self._run(self.module().rename_back)

    # ---- after migrations ----

    def test_after_migrations_it_is_named_cv_designs(self):
        self.assertEqual(cv_name(), NEW_NAME)
        self.assertEqual(
            cv_displays(), {"player_free": "Classic", "player_pro": "3 designs"}
        )

    def test_the_plans_endpoint_shows_classic_and_3_designs(self):
        self.switch(pricing_visible=True)
        free, pro = self.public_cv_cells()
        self.assertEqual((free["name"], free["display"]), (NEW_NAME, "Classic"))
        self.assertEqual((pro["name"], pro["display"]), (NEW_NAME, "3 designs"))
        # The switch itself is unchanged: Pro has the designs, Free doesn't.
        self.assertEqual((free["enabled"], pro["enabled"]), (False, True))

    # ---- the migration on an older database ----

    def test_it_renames_an_untouched_row_and_the_cached_plans_follow(self):
        self.as_seeded_before()
        self.switch(pricing_visible=True)
        free, _ = self.public_cv_cells()  # warms the cache with the old words
        self.assertEqual((free["name"], free["display"]), (OLD_NAME, ""))

        self.assertEqual(self.run_forward(), 3)

        self.assertEqual(cv_name(), NEW_NAME)
        free, pro = self.public_cv_cells()
        self.assertEqual((free["name"], free["display"]), (NEW_NAME, "Classic"))
        self.assertEqual(pro["display"], "3 designs")

    def test_a_name_edited_in_admin_is_left_alone(self):
        Feature.objects.filter(key=KEY).update(name="CV looks")
        PlanFeature.objects.filter(feature__key=KEY).update(display="")

        self.run_forward()

        self.assertEqual(cv_name(), "CV looks")
        # The blank cells are still filled: each is its own value.
        self.assertEqual(
            cv_displays(), {"player_free": "Classic", "player_pro": "3 designs"}
        )

        # And the reverse never touches an edited name either.
        self.run_backward()
        self.assertEqual(cv_name(), "CV looks")

    def test_a_typed_pricing_text_is_left_alone(self):
        self.as_seeded_before()
        PlanFeature.objects.filter(
            feature__key=KEY, plan__key="player_free"
        ).update(display="One design")

        self.run_forward()

        self.assertEqual(
            cv_displays(),
            {"player_free": "One design", "player_pro": "3 designs"},
        )

    def test_a_second_run_writes_nothing(self):
        self.as_seeded_before()
        self.run_forward()
        self.assertEqual(self.run_forward(), 0)

    def test_the_reverse_restores_the_old_name_only(self):
        self.run_backward()
        self.assertEqual(cv_name(), OLD_NAME)
        # Pricing texts stay: a text changes no entitlement.
        self.assertEqual(
            cv_displays(), {"player_free": "Classic", "player_pro": "3 designs"}
        )

        self.run_forward()
        self.assertEqual(cv_name(), NEW_NAME)

    def test_a_missing_row_is_a_no_op(self):
        PlanFeature.objects.filter(feature__key=KEY).delete()
        Feature.objects.filter(key=KEY).delete()

        self.assertEqual(self.run_forward(), 0)
        self.assertEqual(self.run_backward(), 0)
        self.assertFalse(Feature.objects.filter(key=KEY).exists())


class UsageFollowsRoleTests(BillingTestBase):
    """BillingTestBase: p1–p3 are players; owner, coach and staff are coaches."""

    def setUp(self):
        super().setUp()
        self.scout = make_user("sana_scout", "Sana Scout", role=User.Role.SCOUT)

    def as_person(self, user):
        self.client.force_authenticate(user=user)
        response = self.client.get(ENTITLEMENTS)
        self.assertEqual(response.status_code, 200, response.data)
        return {row["key"]: row for row in response.data["data"]["features"]}

    def as_org(self, user):
        response = self.client.get(ENTITLEMENTS, **self._org_headers(user))
        self.assertEqual(response.status_code, 200, response.data)
        return {row["key"]: row for row in response.data["data"]["features"]}

    def watch(self, owner, player):
        return WatchlistEntry.objects.create(
            watchlist=ensure_default_list(owner), owner=owner, player=player
        )

    def clip(self, user):
        return Highlight.objects.create(
            user=user, file_url="https://media.example.com/x.mp4", public_id="x"
        )

    # ---- /billing/entitlements ----

    def test_a_player_has_a_highlights_meter_and_no_watchlist_meter(self):
        self.clip(self.p1)
        rows = self.as_person(self.p1)

        self.assertEqual(rows[str(K.PERSON_HIGHLIGHTS)]["used"], 1)
        self.assertIsNone(rows[str(K.PERSON_WATCHLIST_PLAYERS)]["used"])
        # The feature itself is still listed, only without a number.
        self.assertEqual(rows[str(K.PERSON_WATCHLIST_PLAYERS)]["limit"], 25)

    def test_a_coach_and_a_scout_have_it_the_other_way_round(self):
        for user in (self.coach, self.scout):
            with self.subTest(role=user.role):
                self.watch(user, self.p1)
                self.watch(user, self.p2)
                rows = self.as_person(user)

                self.assertEqual(
                    rows[str(K.PERSON_WATCHLIST_PLAYERS)]["used"], 2
                )
                self.assertIsNone(rows[str(K.PERSON_HIGHLIGHTS)]["used"])

    def test_a_coach_with_nothing_watched_still_sees_zero(self):
        rows = self.as_person(self.coach)
        self.assertEqual(rows[str(K.PERSON_WATCHLIST_PLAYERS)]["used"], 0)

    def test_organizations_are_unchanged_whoever_is_acting(self):
        # The acting person is a coach; an org's meters are the org's own.
        self.make_program()
        rows = self.as_org(self.coach)

        self.assertTrue(all(key.startswith("org.") for key in rows))
        self.assertEqual(rows[str(K.ORG_PROGRAMS)]["used"], 1)
        self.assertEqual(rows[str(K.ORG_MEMBERS)]["used"], 3)
        self.assertEqual(rows[str(K.ORG_BRANCHES)]["used"], 1)
        for key in (K.ORG_ACTIVE_TRIALS, K.ORG_SQUADS, K.ORG_FEATURED_PLAYERS):
            self.assertEqual(rows[str(key)]["used"], 0, key)
        for key in (K.ORG_FACILITY_PHOTOS, K.ORG_ANALYTICS_DAYS):
            self.assertIsNone(rows[str(key)]["used"], key)

    # ---- how the role is read ----

    def test_the_loaded_user_answers_the_role_without_a_query(self):
        account = account_for_user(self.coach)
        with self.assertNumQueries(0):
            self.assertIsNone(used_by(account, K.PERSON_HIGHLIGHTS))
        with self.assertNumQueries(1):  # the count, and nothing else
            self.assertEqual(used_by(account, K.PERSON_WATCHLIST_PLAYERS), 0)

    def test_without_a_loaded_user_it_is_one_cheap_query(self):
        bare = Account(kind=PERSON, id=self.coach.id)
        with self.assertNumQueries(1):  # the role; no count is made
            self.assertIsNone(used_by(bare, K.PERSON_HIGHLIGHTS))

        self.clip(self.p1)
        bare = Account(kind=PERSON, id=self.p1.id)
        with self.assertNumQueries(2):  # the role, then the count
            self.assertEqual(used_by(bare, K.PERSON_HIGHLIGHTS), 1)

    def test_a_role_change_moves_the_meter(self):
        self.clip(self.p1)
        User.objects.filter(pk=self.p1.pk).update(role=User.Role.COACH)
        self.p1.refresh_from_db()

        rows = self.as_person(self.p1)
        self.assertIsNone(rows[str(K.PERSON_HIGHLIGHTS)]["used"])
        self.assertEqual(rows[str(K.PERSON_WATCHLIST_PLAYERS)]["used"], 0)


class WatchlistLimitStillCountsTests(ScoutingTestBase):
    """
    used_by is display only. WatchlistService counts for itself, so the limit
    refuses at its number even if the meter were never asked.
    """

    def test_a_coach_is_refused_at_25_on_free(self):
        self.free()
        self.bulk_entries(self.many_players(25), owner=self.coach)

        with patch(
            "apps.billing.usage.used_by",
            side_effect=AssertionError("used_by is display only"),
        ):
            response = self.add(self.p1, user=self.coach)

        self.assert_plan_limit(
            response, K.PERSON_WATCHLIST_PLAYERS, limit=25, used=25,
            plan="player_free", upgrade="player_pro", message=PLAN_LIMIT_MESSAGE,
        )
        self.assertFalse(
            WatchlistEntry.objects.filter(owner=self.coach, player=self.p1).exists()
        )

    def test_the_25th_still_fits(self):
        self.free()
        self.bulk_entries(self.many_players(24), owner=self.scout)
        self.assertEqual(self.add(self.p1).status_code, 201)
