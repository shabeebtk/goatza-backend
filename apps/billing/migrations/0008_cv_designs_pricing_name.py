"""
Pro Phase 3B fixes: person.cv_designs is "CV designs" on /pricing, with
"Classic" (Free) and "3 designs" (Pro) in its cells.

"Save as PDF" is free for everyone and never gated, so the old name "CV
designs + PDF", with a dash under Free, read as if Free players lose the PDF.

``seed_catalog`` never overwrites a row, so catalog.py's new words reach only
a fresh database. This changes only what nobody edited:

  * the Feature's name, only while it is still exactly the old seeded name;
  * the Free and Pro pricing texts, only while they are still blank.

A missing row is left missing. The reverse puts the old name back, only while
the name is still exactly "CV designs"; the pricing texts are left, as 0003
leaves its own: a text changes no entitlement.

update() sends no signals, so the cached catalog (and with it
/public/billing/plans) is cleared here, as 0003 and 0007 do. Words decide no
Pro badge, so there is no badge sync.
"""

from django.db import migrations

KEY = "person.cv_designs"
OLD_NAME = "CV designs + PDF"
NEW_NAME = "CV designs"
DISPLAYS = {
    "player_free": "Classic",
    "player_pro": "3 designs",
}


def _changed():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def rename(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")
    PlanFeature = apps.get_model("billing", "PlanFeature")

    changed = Feature.objects.filter(key=KEY, name=OLD_NAME).update(
        name=NEW_NAME
    )
    for plan_key, display in DISPLAYS.items():
        changed += PlanFeature.objects.filter(
            plan__key=plan_key, feature__key=KEY, display=""
        ).update(display=display)

    if changed:
        _changed()
    return changed


def rename_back(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")

    changed = Feature.objects.filter(key=KEY, name=NEW_NAME).update(
        name=OLD_NAME
    )
    if changed:
        _changed()
    return changed


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0007_launch_cv_designs_and_match_stats"),
    ]

    operations = [
        migrations.RunPython(rename, rename_back),
    ]
