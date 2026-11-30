"""
Pro Phase 3B, Stage 1: the watchlist limit joins the catalog, and two features
stop being "Soon" — person.scout_tools and org.enquiry_tools.

1. ``seed_catalog``, so ``person.watchlist_players`` and its plan values
   exist (it creates only what is missing and never overwrites an edited
   value). On a database seeded before this feature existed the new row lands
   at the END of the person list (its index in catalog.py collides with a row
   already there), so a row created HERE is moved to sit right after
   scout_tools, the pricing order catalog.py gives it. A row that already
   existed is left exactly where it is.
2. ``Feature.is_available = True`` for the two keys. Step 1 has already
   created any row catalog.py names and the database lacks, so the flip
   always finds them. The reverse puts them back to "Soon" and treats a
   missing row as nothing to do; the new row is not removed on the way back
   (an account's override could point at it), the same as 0002.

update() and bulk_create() send no signals, so the cached catalog is cleared
here, as the seed command does. Availability decides no Pro badge, and the new
feature is not the badge, so there is no badge sync.
"""

from django.db import migrations

from apps.billing.catalog import seed_catalog

NEW_KEY = "person.watchlist_players"
AFTER_KEY = "person.scout_tools"
LAUNCHED = ("person.scout_tools", "org.enquiry_tools")


def _cleared_cache():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def _set_available(Feature, value):
    return Feature.objects.filter(key__in=LAUNCHED).exclude(
        is_available=value
    ).update(is_available=value)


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

    if not existed:
        after = Feature.objects.filter(key=AFTER_KEY).first()
        if after is not None:
            changed += Feature.objects.filter(key=NEW_KEY).update(
                sort_order=after.sort_order + 5
            )

    changed += _set_available(Feature, True)
    if changed:
        _cleared_cache()


def back_to_soon(apps, schema_editor):
    if _set_available(apps.get_model("billing", "Feature"), False):
        _cleared_cache()


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0005_launch_phase3a_features"),
    ]

    operations = [
        migrations.RunPython(launch, back_to_soon),
    ]
