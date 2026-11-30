"""
Seed the plan catalog (apps/billing/catalog.py): the features, the plans, what
each plan includes, the prices and the switchboard row.

    python manage.py seed_billing_catalog
    python manage.py seed_billing_catalog --reset

The migrations already run it, so this is for after adding a feature to the
catalog, or to put the seeded values back.

RE-RUNNABLE: it creates what is missing and never overwrites a value that was
edited in the admin, so a second run changes nothing. ``--reset`` does
overwrite: every row the catalog names goes back to what the file says. It
never touches the three launch switches.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.billing.catalog import seed_catalog
from apps.billing.models import (
    BillingSettings,
    Feature,
    Plan,
    PlanFeature,
    PlanPrice,
)
from apps.billing.signals import catalog_changed


class Command(BaseCommand):
    help = "Seed the plan catalog (idempotent; --reset restores its values)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset", action="store_true",
            help="Overwrite edited values with the catalog's own.",
        )

    def handle(self, *args, **options):
        with transaction.atomic():
            counts = seed_catalog(
                Feature, Plan, PlanFeature, PlanPrice, BillingSettings,
                reset=options["reset"],
            )
            # The seed writes in bulk, which sends no signals.
            if any(counts.values()):
                catalog_changed()

        self.stdout.write(
            self.style.SUCCESS(
                "Billing catalog: "
                f"{counts['features']} features, {counts['plans']} plans, "
                f"{counts['plan_features']} plan values, "
                f"{counts['prices']} prices and {counts['settings']} settings "
                f"rows created, {counts['reset']} reset."
            )
        )
