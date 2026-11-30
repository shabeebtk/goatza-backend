"""
Seed the plan catalog: every feature, plan, plan value and price, and the
switchboard row with every switch off.

The same function the management command uses, over the historical models. It
creates only what is missing, so running it against a database that was seeded
by hand changes nothing. Nothing is undone on the way back: the tables go with
0001, and an account's grants must not be silently orphaned from their plans.
"""

from django.db import migrations

from apps.billing.catalog import seed_catalog


def seed(apps, schema_editor):
    seed_catalog(
        apps.get_model("billing", "Feature"),
        apps.get_model("billing", "Plan"),
        apps.get_model("billing", "PlanFeature"),
        apps.get_model("billing", "PlanPrice"),
        apps.get_model("billing", "BillingSettings"),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
