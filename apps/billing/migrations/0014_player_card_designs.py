"""
The player card (apps/matches, GET /matches/card/player):

    person.player_card_designs   switch   default open; Free: Ultimate, Pro: all 5

``seed_catalog`` creates the missing row and its plan values, and never
overwrites a row that is already there. On a database seeded before this
feature existed its catalog index is taken, so a row created HERE is placed
right after person.match_card_designs: everything below that moves down by ten
first, which keeps whatever order an admin chose. A row that already existed
(a fresh database, where 0002 seeded today's catalog) is left where it is.

update() and bulk_create() send no signals, so the cached catalog is cleared
here. Not the Pro badge, so no badge sync. The reverse removes nothing (an
account's override could point at the row), like 0011 and 0013.
"""

from django.db import migrations
from django.db.models import F

from apps.billing.catalog import seed_catalog

AFTER_KEY = "person.match_card_designs"
NEW_KEY = "person.player_card_designs"


def _cleared_cache():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def launch(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")
    existed = Feature.objects.filter(key=NEW_KEY).exists()

    counts = seed_catalog(
        Feature,
        apps.get_model("billing", "Plan"),
        apps.get_model("billing", "PlanFeature"),
        apps.get_model("billing", "PlanPrice"),
        apps.get_model("billing", "BillingSettings"),
    )
    changed = sum(counts.values())

    after = Feature.objects.filter(key=AFTER_KEY).first()
    if after is not None and not existed:
        (
            Feature.objects
            .filter(audience="person", sort_order__gt=after.sort_order)
            .exclude(key=NEW_KEY)
            .update(sort_order=F("sort_order") + 10)
        )
        Feature.objects.filter(key=NEW_KEY).update(sort_order=after.sort_order + 1)
        changed += 1

    if changed:
        _cleared_cache()


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0013_match_diary_features"),
    ]

    operations = [
        migrations.RunPython(launch, migrations.RunPython.noop),
    ]
