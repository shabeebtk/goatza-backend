"""
Training (apps/training) adds four person features:

    person.training_routines      limit   Free 3, Pro no limit
    person.training_history_days  limit   Free 90 days, Pro the full history
    person.training_pro_library   switch  Pro
    person.training_card_designs  switch  Pro (Free: classic)

Their defaults are EVERYTHING OPEN (no cap, full history, both switches on),
so while plans are off nobody's training changes.

1. ``seed_catalog``, so the four rows and their plan values exist (it creates
   only what is missing and never overwrites an edited value).
2. On a database seeded before these features existed, the new rows land at
   the END of the person list (their indexes in catalog.py collide with rows
   already there), so rows created HERE are moved to sit right after
   person.match_stats, in catalog order — the 0006 technique. A row that
   already existed is left exactly where it is.

update() and bulk_create() send no signals, so the cached catalog is cleared
here. None of these is the Pro badge, so there is no badge sync. The reverse
removes nothing (an account's override could point at a row), like 0006.
"""

from django.db import migrations

from apps.billing.catalog import seed_catalog

NEW_KEYS = (
    "person.training_routines",
    "person.training_history_days",
    "person.training_pro_library",
    "person.training_card_designs",
)
AFTER_KEY = "person.match_stats"


def _cleared_cache():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def seed(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")
    existed = set(
        Feature.objects.filter(key__in=NEW_KEYS).values_list("key", flat=True)
    )

    counts = seed_catalog(
        Feature,
        apps.get_model("billing", "Plan"),
        apps.get_model("billing", "PlanFeature"),
        apps.get_model("billing", "PlanPrice"),
        apps.get_model("billing", "BillingSettings"),
    )
    changed = sum(counts.values())

    after = Feature.objects.filter(key=AFTER_KEY).first()
    if after is not None:
        # Two apart, so the next row (catalog order: +10) stays after them.
        for step, key in enumerate(NEW_KEYS, start=1):
            if key in existed:
                continue
            changed += Feature.objects.filter(key=key).update(
                sort_order=after.sort_order + step * 2
            )

    if changed:
        _cleared_cache()


def nothing(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0010_launch_monthly_credits"),
    ]

    operations = [
        migrations.RunPython(seed, nothing),
    ]
