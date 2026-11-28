"""
Fill the pricing text (``PlanFeature.display``) the catalog gained after 0002
seeded it: "7 days" / "90 days" for org.analytics_days, where the pricing
table showed a bare "7" and "90".

Only a BLANK display is filled, so a text an admin typed is never overwritten,
and a second run writes nothing. On a fresh database 0002 already seeds the
texts and this finds nothing to do. Nothing is undone on the way back: a
text left behind changes no limit.
"""

from django.db import migrations

from apps.billing.catalog import fill_blank_displays


def fill_displays(apps, schema_editor):
    filled = fill_blank_displays(apps.get_model("billing", "PlanFeature"))
    if filled:
        # update() sends no signals, so clear the cached catalog ourselves,
        # as the seed command does. Pricing text decides no entitlement, so
        # there is no badge to re-sync.
        from apps.billing.signals import catalog_changed

        catalog_changed(badges=False)
    return filled


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0002_seed_catalog"),
    ]

    operations = [
        migrations.RunPython(fill_displays, migrations.RunPython.noop),
    ]
