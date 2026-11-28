"""
Pro Phase 3B's catalog migrations.

0006 seeds ``person.watchlist_players`` (a row it creates sits right after
``person.scout_tools``) and takes ``person.scout_tools`` and
``org.enquiry_tools`` out of "Soon"; 0007 does the same for
``person.cv_designs`` and ``person.match_stats``. Both reverse to "Soon" and
treat a missing row as nothing to do. Same style as Phase3ALaunchTests.
"""

from importlib import import_module

from django.apps import apps as django_apps
from rest_framework.test import APITestCase

from apps.billing.catalog import FeatureKey
from apps.billing.models import Feature, PlanFeature
from apps.billing.tests.base import PlansMixin

K = FeatureKey

STAGE_1 = (K.PERSON_SCOUT_TOOLS, K.ORG_ENQUIRY_TOOLS)
STAGE_2 = (K.PERSON_CV_DESIGNS, K.PERSON_MATCH_STATS)


def availability():
    return dict(Feature.objects.values_list("key", "is_available"))


class WatchlistFeatureTests(PlansMixin, APITestCase):

    def test_the_new_limit_exists_with_its_values(self):
        feature = Feature.objects.get(key=str(K.PERSON_WATCHLIST_PLAYERS))
        self.assertEqual(feature.audience, "person")
        self.assertEqual(feature.kind, "limit")
        self.assertEqual(feature.name, "Watchlist players (coaches & scouts)")
        self.assertEqual((feature.unit, feature.unit_singular), ("players", "player"))
        self.assertEqual(feature.default_limit, 25)
        self.assertEqual(
            feature.limit_message,
            "Your plan includes {count} on your watchlists. Remove one to add "
            "another.",
        )

        values = {
            row.plan.key: (row.limit, row.display)
            for row in PlanFeature.objects.select_related("plan").filter(
                feature=feature
            )
        }
        self.assertEqual(
            values,
            {"player_free": (25, "25 players"), "player_pro": (None, "No limit")},
        )

    def test_it_follows_scout_tools_in_pricing_order(self):
        keys = list(
            Feature.objects.filter(audience="person")
            .order_by("sort_order", "key").values_list("key", flat=True)
        )
        scout = keys.index(str(K.PERSON_SCOUT_TOOLS))
        self.assertEqual(keys[scout + 1], str(K.PERSON_WATCHLIST_PLAYERS))


class Phase3BStage1LaunchTests(PlansMixin, APITestCase):

    migration = "apps.billing.migrations.0006_phase3b_scouting_and_enquiry_tools"

    def module(self):
        return import_module(self.migration)

    def test_scout_and_enquiry_tools_are_available(self):
        available = availability()
        for key in STAGE_1:
            self.assertTrue(available[str(key)], key)

    def test_it_reverses_to_soon_and_leaves_the_rest(self):
        before = availability()
        self.module().back_to_soon(django_apps, None)
        after = availability()
        for key in STAGE_1:
            self.assertFalse(after[str(key)], key)
        launched = {str(key) for key in STAGE_1}
        for key, value in before.items():
            if key not in launched:
                self.assertEqual(after[key], value, key)
        # The new limit is not removed on the way back.
        self.assertIn(str(K.PERSON_WATCHLIST_PLAYERS), after)

        self.module().launch(django_apps, None)
        for key in STAGE_1:
            self.assertTrue(availability()[str(key)], key)

    def test_the_reverse_ignores_a_missing_row(self):
        key = str(K.ORG_ENQUIRY_TOOLS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()

        self.module().back_to_soon(django_apps, None)
        after = availability()
        self.assertNotIn(key, after)
        self.assertFalse(after[str(K.PERSON_SCOUT_TOOLS)])

    def test_launch_seeds_a_missing_row_first_and_never_fails(self):
        # Step 1 is the seed, which creates whatever catalog.py names and the
        # database lacks; the flip then finds the row. Nothing raises.
        key = str(K.ORG_ENQUIRY_TOOLS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()
        Feature.objects.filter(key=str(K.PERSON_SCOUT_TOOLS)).update(
            is_available=False
        )

        self.module().launch(django_apps, None)
        after = availability()
        self.assertTrue(after[key])
        self.assertTrue(after[str(K.PERSON_SCOUT_TOOLS)])

    def test_a_row_it_creates_lands_after_scout_tools(self):
        key = str(K.PERSON_WATCHLIST_PLAYERS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()

        self.module().launch(django_apps, None)

        scout = Feature.objects.get(key=str(K.PERSON_SCOUT_TOOLS))
        created = Feature.objects.get(key=key)
        self.assertEqual(created.sort_order, scout.sort_order + 5)
        self.assertEqual(
            PlanFeature.objects.filter(feature=created).count(), 2
        )

    def test_a_row_that_already_existed_is_not_moved(self):
        key = str(K.PERSON_WATCHLIST_PLAYERS)
        Feature.objects.filter(key=key).update(sort_order=999)
        self.module().launch(django_apps, None)
        self.assertEqual(Feature.objects.get(key=key).sort_order, 999)


class Phase3BStage2LaunchTests(PlansMixin, APITestCase):

    migration = "apps.billing.migrations.0007_launch_cv_designs_and_match_stats"

    def module(self):
        return import_module(self.migration)

    def test_cv_designs_and_match_stats_are_available(self):
        available = availability()
        for key in STAGE_2:
            self.assertTrue(available[str(key)], key)

    def test_it_reverses_to_soon_and_ignores_missing_rows(self):
        before = availability()
        self.module().back_to_soon(django_apps, None)
        after = availability()
        for key in STAGE_2:
            self.assertFalse(after[str(key)], key)
        launched = {str(key) for key in STAGE_2}
        for key, value in before.items():
            if key not in launched:
                self.assertEqual(after[key], value, key)

        key = str(K.PERSON_MATCH_STATS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()
        self.module().launch(django_apps, None)
        after = availability()
        self.assertNotIn(key, after)
        self.assertTrue(after[str(K.PERSON_CV_DESIGNS)])
