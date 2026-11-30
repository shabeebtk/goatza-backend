"""
Seed the boost prices, in credits (``apps.boosts.catalog.PRICES``): trial
150 / 300 / 500, post 50 / 100 / 175, page 100 / 200 / 350, profile
75 / 150 / 250 for 3 / 7 / 14 days.

Created only when missing; an edited price is never overwritten. The way back
deletes only prices still exactly as seeded.
"""

from django.db import migrations

from apps.boosts.catalog import seed_prices, unseed_prices


def seed(apps, schema_editor):
    seed_prices(apps.get_model("boosts", "BoostPrice"))


def unseed(apps, schema_editor):
    unseed_prices(apps.get_model("boosts", "BoostPrice"))


class Migration(migrations.Migration):

    dependencies = [
        ("boosts", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
