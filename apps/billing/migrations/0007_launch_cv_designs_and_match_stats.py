"""
Pro Phase 3B, Stage 2: person.cv_designs and person.match_stats stop being
"Soon".

``seed_catalog`` never overwrites a row, so dropping ``available=False`` from
catalog.py changes nothing on a database that was already seeded; this sets
``Feature.is_available`` for those two keys only. A missing row is left
missing (the catalog's own default answers for it, rule 3). The reverse puts
them back to "Soon".

update() sends no signals, so the cached catalog is cleared here, as the seed
command does. Availability decides no Pro badge, so there is no badge sync.
"""

from django.db import migrations

KEYS = (
    "person.cv_designs",
    "person.match_stats",
)


def _set_available(apps, value):
    Feature = apps.get_model("billing", "Feature")
    changed = Feature.objects.filter(key__in=KEYS).exclude(
        is_available=value
    ).update(is_available=value)
    if changed:
        from apps.billing.signals import catalog_changed

        catalog_changed(badges=False)
    return changed


def launch(apps, schema_editor):
    _set_available(apps, True)


def back_to_soon(apps, schema_editor):
    _set_available(apps, False)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0006_phase3b_scouting_and_enquiry_tools"),
    ]

    operations = [
        migrations.RunPython(launch, back_to_soon),
    ]
