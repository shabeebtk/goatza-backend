"""
The Match diary upgrade (apps/matches):

  * ``person.match_stats`` OPENS TO EVERYONE until plans go live: its default
    becomes True. The row was seeded long ago and the seed never overwrites
    one, so this sets ``Feature.default_enabled``. What the plans include
    (Free: no, Pro: yes) does not change.
  * Five new person features, every default open:

        person.match_photos        limit   Free 1, Pro 5 per match
        person.match_video_link    switch  Pro
        person.match_goal_details  switch  Pro
        person.match_card_designs  switch  Pro (Free: classic)
        person.match_report        switch  Pro

``seed_catalog`` creates the missing rows and their plan values. On a database
seeded before these features existed they would land on indexes that are taken,
so rows created HERE are placed right after person.match_stats: everything
below it moves down by ten first, which keeps whatever order an admin chose. A
row that already existed is left where it is.

update() and bulk_create() send no signals, so the cached catalog is cleared
here. None of these is the Pro badge, so there is no badge sync. The reverse
puts the match_stats default back and removes nothing (an account's override
could point at a row), like 0011.
"""

from django.db import migrations
from django.db.models import F

from apps.billing.catalog import seed_catalog

STATS_KEY = "person.match_stats"
NEW_KEYS = (
    "person.match_photos",
    "person.match_video_link",
    "person.match_goal_details",
    "person.match_card_designs",
    "person.match_report",
)


def _cleared_cache():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def _set_stats_default(Feature, value) -> int:
    return (
        Feature.objects.filter(key=STATS_KEY)
        .exclude(default_enabled=value)
        .update(default_enabled=value)
    )


def launch(apps, schema_editor):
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
    changed += _set_stats_default(Feature, True)

    created = [key for key in NEW_KEYS if key not in existed]
    after = Feature.objects.filter(key=STATS_KEY).first()
    if after is not None and created:
        (
            Feature.objects
            .filter(audience="person", sort_order__gt=after.sort_order)
            .exclude(key__in=NEW_KEYS)
            .update(sort_order=F("sort_order") + 10)
        )
        for step, key in enumerate(created, start=1):
            Feature.objects.filter(key=key).update(
                sort_order=after.sort_order + step
            )
        changed += len(created)

    if changed:
        _cleared_cache()


def stats_back_to_pro(apps, schema_editor):
    if _set_stats_default(apps.get_model("billing", "Feature"), False):
        _cleared_cache()


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0012_training_pro_library_name"),
    ]

    operations = [
        migrations.RunPython(launch, stats_back_to_pro),
    ]
