"""The catalog: person.watchlist_players exists with its values, and
person.scout_tools and org.enquiry_tools are out of "Soon" (billing 0006)."""

from importlib import import_module

from django.apps import apps as django_apps
from rest_framework.test import APITestCase

from apps.billing.catalog import FeatureKey
from apps.billing.models import Feature, PlanFeature
from apps.billing.tests.base import PlansMixin

K = FeatureKey
LAUNCHED = (K.PERSON_SCOUT_TOOLS, K.ORG_ENQUIRY_TOOLS)


class WatchlistFeatureTests(PlansMixin, APITestCase):

    def test_the_new_feature_and_its_plan_values(self):
        feature = Feature.objects.get(key=str(K.PERSON_WATCHLIST_PLAYERS))
        self.assertEqual(
            (feature.audience, feature.kind, feature.name, feature.unit,
             feature.unit_singular, feature.default_limit, feature.is_available),
            ("person", "limit", "Watchlist players (coaches & scouts)", "players",
             "player", 25, True),
        )
        self.assertEqual(
            feature.limit_message,
            "Your plan includes {count} on your watchlists. Remove one to add another.",
        )
        values = {
            row.plan.key: (row.limit, row.display)
            for row in PlanFeature.objects.filter(feature=feature).select_related("plan")
        }
        self.assertEqual(
            values, {"player_free": (25, "25 players"), "player_pro": (None, "No limit")}
        )

    def test_it_sits_right_after_scout_tools(self):
        order = list(
            Feature.objects.filter(audience="person")
            .order_by("sort_order", "key").values_list("key", flat=True)
        )
        position = order.index(str(K.PERSON_SCOUT_TOOLS))
        self.assertEqual(order[position + 1], str(K.PERSON_WATCHLIST_PLAYERS))

    def test_scout_tools_and_enquiry_tools_are_available(self):
        available = dict(Feature.objects.values_list("key", "is_available"))
        for key in LAUNCHED:
            self.assertTrue(available[str(key)], key)
        # Monthly credits left "Soon" with boosts (billing 0010, Phase 4B).
        self.assertTrue(available[str(K.PERSON_MONTHLY_CREDITS)])
        self.assertTrue(available[str(K.ORG_MONTHLY_CREDITS)])


class Migration0006Tests(PlansMixin, APITestCase):

    def setUp(self):
        super().setUp()
        self.migration = import_module(
            "apps.billing.migrations.0006_phase3b_scouting_and_enquiry_tools"
        )

    def availability(self):
        return dict(Feature.objects.values_list("key", "is_available"))

    def test_it_reverses_to_soon_and_back(self):
        before = self.availability()

        self.migration.back_to_soon(django_apps, None)
        after = self.availability()
        for key in LAUNCHED:
            self.assertFalse(after[str(key)], key)
        for key, value in before.items():
            if key not in {str(k) for k in LAUNCHED}:
                self.assertEqual(after[key], value, key)

        self.migration.launch(django_apps, None)
        self.assertEqual(self.availability(), before)

    def test_a_missing_watchlist_row_is_created_after_scout_tools(self):
        key = str(K.PERSON_WATCHLIST_PLAYERS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()

        self.migration.launch(django_apps, None)

        scout = Feature.objects.get(key=str(K.PERSON_SCOUT_TOOLS))
        created = Feature.objects.get(key=key)
        self.assertEqual(created.sort_order, scout.sort_order + 5)
        self.assertEqual(PlanFeature.objects.filter(feature=created).count(), 2)

    def test_an_existing_row_is_left_where_it_is(self):
        key = str(K.PERSON_WATCHLIST_PLAYERS)
        Feature.objects.filter(key=key).update(sort_order=999, name="Edited")
        self.migration.launch(django_apps, None)
        row = Feature.objects.get(key=key)
        self.assertEqual((row.sort_order, row.name), (999, "Edited"))

    def test_the_reverse_ignores_missing_rows(self):
        key = str(K.PERSON_SCOUT_TOOLS)
        PlanFeature.objects.filter(feature__key=key).delete()
        Feature.objects.filter(key=key).delete()
        self.migration.back_to_soon(django_apps, None)
        self.assertNotIn(key, self.availability())
        self.assertFalse(self.availability()[str(K.ORG_ENQUIRY_TOOLS)])
