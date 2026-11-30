"""The catalog: what a migration seeds, and what re-seeding may and may not change."""

import importlib
import io
from unittest.mock import patch

from django.apps import apps as installed_apps
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.billing import catalog
from apps.billing.catalog import FeatureKey
from apps.billing.models import (
    BillingSettings,
    Feature,
    Plan,
    PlanFeature,
    PlanPrice,
)
from apps.billing.services.grant_service import ensure_plan_features
from apps.billing.tests.base import seed

fill_display_migration = importlib.import_module(
    "apps.billing.migrations.0003_fill_plan_feature_display"
)


class SeedTests(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        seed()

    def test_every_key_is_in_the_catalog_and_nothing_else(self):
        listed = {
            entry["key"]
            for entries in catalog.FEATURES.values() for entry in entries
        }
        self.assertEqual(listed, set(FeatureKey.values))

    def test_everything_is_seeded(self):
        self.assertEqual(
            set(Feature.objects.values_list("key", flat=True)),
            set(FeatureKey.values),
        )
        # The membership plans: the catalog's own. The credits plans (Plan.kind)
        # are seeded by credits 0002 and tested there.
        memberships = Plan.objects.filter(kind="membership")
        self.assertEqual(
            list(memberships.order_by("key").values_list("key", "name", "tier", "is_default")),
            [
                ("club_free", "Free", "free", True),
                ("club_pro", "Club Pro", "pro", False),
                ("player_free", "Free", "free", True),
                ("player_pro", "Player Pro", "pro", False),
            ],
        )
        self.assertTrue(all(Plan.objects.values_list("is_public", flat=True)))
        # Every plan × every feature of its audience.
        for plan in memberships:
            self.assertEqual(
                plan.plan_features.count(),
                Feature.objects.filter(audience=plan.audience).count(),
                plan.key,
            )
        prices = set(
            PlanPrice.objects.filter(
                is_active=True, plan__kind="membership"
            ).values_list("plan__key", "currency", "interval", "amount")
        )
        self.assertEqual(prices, {
            ("player_pro", "INR", "month", 9900),
            ("player_pro", "INR", "year", 79900),
            ("club_pro", "INR", "month", 99900),
            ("club_pro", "INR", "year", 799900),
        })

    def test_every_switch_starts_off(self):
        solo = BillingSettings.objects.get()
        self.assertEqual(solo.pk, 1)
        self.assertFalse(solo.plans_live)
        self.assertFalse(solo.pricing_visible)
        self.assertFalse(solo.subscriptions_open)
        self.assertFalse(solo.credits_open)
        self.assertFalse(solo.boosts_open)

    def test_seeded_rows_pass_their_own_rules(self):
        for model in (Feature, Plan, PlanFeature, PlanPrice, BillingSettings):
            for row in model.objects.all():
                row.full_clean()

    def test_a_second_run_changes_nothing(self):
        self.assertFalse(any(seed().values()))

    def test_the_command_twice_changes_nothing(self):
        out = io.StringIO()
        call_command("seed_billing_catalog", stdout=out)
        self.assertIn("0 features, 0 plans, 0 plan values, 0 prices", out.getvalue())

    def test_an_edited_value_survives_a_re_seed(self):
        PlanFeature.objects.filter(
            plan__key="club_free", feature__key="org.squads"
        ).update(limit=7)
        Feature.objects.filter(key="org.squads").update(name="Groups")
        PlanPrice.objects.filter(plan__key="club_pro", interval="month").update(
            is_active=False
        )

        self.assertFalse(any(seed().values()))

        self.assertEqual(
            PlanFeature.objects.get(
                plan__key="club_free", feature__key="org.squads"
            ).limit,
            7,
        )
        self.assertEqual(Feature.objects.get(key="org.squads").name, "Groups")
        # A price switched off on purpose does not come back by itself.
        self.assertFalse(
            PlanPrice.objects.filter(
                plan__key="club_pro", interval="month", is_active=True
            ).exists()
        )

    def test_a_missing_row_is_put_back(self):
        PlanFeature.objects.filter(feature__key="org.squads").delete()
        self.assertEqual(seed()["plan_features"], 2)

    def test_reset_restores_the_values_and_leaves_the_switches(self):
        PlanFeature.objects.filter(
            plan__key="club_free", feature__key="org.squads"
        ).update(limit=7)
        Feature.objects.filter(key="org.squads").update(enforced=False, name="Groups")
        PlanPrice.objects.filter(plan__key="club_pro", interval="month").update(amount=1)
        Plan.objects.filter(key="club_pro").update(name="Renamed")
        BillingSettings.objects.update(plans_live=True)

        counts = seed(reset=True)

        self.assertEqual(counts["reset"], 4)
        self.assertEqual(
            PlanFeature.objects.get(
                plan__key="club_free", feature__key="org.squads"
            ).limit,
            2,
        )
        squads = Feature.objects.get(key="org.squads")
        self.assertEqual((squads.name, squads.enforced), ("Squads", True))
        self.assertEqual(
            PlanPrice.objects.get(plan__key="club_pro", interval="month").amount, 99900
        )
        self.assertEqual(Plan.objects.get(key="club_pro").name, "Club Pro")
        # The launch switches are not catalog values.
        self.assertTrue(BillingSettings.objects.get().plans_live)

        self.assertFalse(any(seed(reset=True).values()))

    def test_reset_gives_the_default_back_to_the_seeded_plan(self):
        Plan.objects.filter(key="club_free").update(is_default=False)
        Plan.objects.filter(key="club_pro").update(is_default=True)

        seed(reset=True)

        self.assertEqual(
            Plan.objects.get(audience="organization", is_default=True).key, "club_free"
        )

    def test_a_default_moved_elsewhere_is_respected_when_a_plan_comes_back(self):
        Plan.objects.filter(key="club_pro").update(is_default=False)
        PlanFeature.objects.filter(plan__key="club_free").delete()
        Plan.objects.filter(key="club_free").delete()
        Plan.objects.filter(key="club_pro").update(is_default=True)

        seed()

        self.assertFalse(Plan.objects.get(key="club_free").is_default)

    def test_a_model_without_a_column_is_not_given_it(self):
        """A later phase's columns must not break this phase's data migration."""
        values = catalog._fit(Plan, {"name": "x", "not_a_column_yet": 1})
        self.assertEqual(values, {"name": "x"})

    def test_the_command_clears_the_caches_once(self):
        Feature.objects.filter(key="org.squads").update(name="Groups")
        with patch("apps.billing.signals.enqueue") as enqueue, patch(
            "apps.billing.signals.bust_catalog"
        ) as bust, self.captureOnCommitCallbacks(execute=True):
            call_command("seed_billing_catalog", "--reset", stdout=io.StringIO())
        self.assertEqual(bust.call_count, 1)
        self.assertEqual(enqueue.call_count, 1)


class DisplayMigrationTests(TestCase):
    """billing 0003: the pricing text the catalog gained after it was seeded."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        seed()

    def analytics(self):
        return PlanFeature.objects.filter(
            feature__key=FeatureKey.ORG_ANALYTICS_DAYS
        )

    def display(self, plan_key):
        return self.analytics().get(plan__key=plan_key).display

    def run_migration(self):
        """The migration's own function, as migrate calls it."""
        with patch("apps.billing.signals.bust_catalog") as bust, patch(
            "apps.billing.signals.enqueue"
        ) as enqueue, self.captureOnCommitCallbacks(execute=True):
            filled = fill_display_migration.fill_displays(installed_apps, None)
        # Pricing text decides no entitlement: the cache, never the badges.
        enqueue.assert_not_called()
        return filled, bust.call_count

    def test_after_migrate_the_analytics_rows_carry_their_display(self):
        self.assertEqual(self.display("club_free"), "7 days")
        self.assertEqual(self.display("club_pro"), "90 days")

    def test_a_blank_display_is_filled_and_a_second_run_is_a_no_op(self):
        # What a database seeded before the catalog had the text looks like.
        self.analytics().update(display="")

        self.assertEqual(self.run_migration(), (2, 1))
        self.assertEqual(self.display("club_free"), "7 days")
        self.assertEqual(self.display("club_pro"), "90 days")

        self.assertEqual(self.run_migration(), (0, 0))

    def test_a_display_an_admin_typed_survives_a_re_run(self):
        self.analytics().filter(plan__key="club_free").update(display="One week")
        self.analytics().filter(plan__key="club_pro").update(display="")

        self.assertEqual(self.run_migration(), (1, 1))
        self.assertEqual(self.display("club_free"), "One week")
        self.assertEqual(self.display("club_pro"), "90 days")

    def test_other_rows_are_left_alone(self):
        squads = PlanFeature.objects.get(
            plan__key="club_free", feature__key=FeatureKey.ORG_SQUADS
        )
        self.run_migration()
        squads.refresh_from_db()
        self.assertEqual(squads.display, "")


class ModelRuleTests(TestCase):

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        seed()

    def test_a_feature_key_must_be_one_the_code_knows(self):
        with self.assertRaises(ValidationError):
            Feature.objects.create(
                key="org.unheard_of", audience="organization", kind="switch", name="X"
            )

    def test_a_limit_needs_the_words_for_what_it_counts(self):
        feature = Feature.objects.get(key="org.squads")
        feature.unit_singular = ""
        with self.assertRaises(ValidationError):
            feature.save()

    def test_a_message_may_only_use_known_placeholders(self):
        feature = Feature.objects.get(key="org.squads")
        feature.limit_message = "You have {cuont}."
        with self.assertRaises(ValidationError) as caught:
            feature.save()
        self.assertIn("{cuont}", str(caught.exception))

    def test_one_default_plan_per_audience(self):
        pro = Plan.objects.get(key="club_pro")
        pro.is_default = True
        with self.assertRaises(ValidationError):
            pro.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Plan.objects.filter(key="club_pro").update(is_default=True)

    def test_a_plan_only_takes_features_of_its_audience(self):
        row = PlanFeature(
            plan=Plan.objects.get(key="club_free"),
            feature=Feature.objects.get(key="person.highlights"),
        )
        with self.assertRaises(ValidationError):
            row.save()

    def test_one_active_price_per_currency_and_interval(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            PlanPrice.objects.create(
                plan=Plan.objects.get(key="club_pro"), interval="month", amount=1
            )
        PlanPrice.objects.create(
            plan=Plan.objects.get(key="club_pro"), interval="month", amount=1,
            is_active=False,
        )

    def test_the_settings_are_one_row(self):
        self.assertEqual(BillingSettings.get_solo().pk, BillingSettings.get_solo().pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            BillingSettings.objects.bulk_create([BillingSettings(pk=2)])
        solo = BillingSettings(plans_live=True)
        solo.save()
        self.assertEqual(BillingSettings.objects.count(), 1)
        self.assertTrue(BillingSettings.get_solo().plans_live)

    def test_a_new_plan_gets_rows_that_change_nothing(self):
        plan = Plan.objects.create(
            key="club_max", audience="organization", name="Club Max", tier="pro"
        )
        created = ensure_plan_features(plan)
        self.assertEqual(
            created, Feature.objects.filter(audience="organization").count()
        )
        self.assertEqual(ensure_plan_features(plan), 0)
        squads = plan.plan_features.get(feature__key="org.squads")
        export = plan.plan_features.get(feature__key="org.applicant_export")
        self.assertEqual((squads.limit, export.enabled), (0, False))
