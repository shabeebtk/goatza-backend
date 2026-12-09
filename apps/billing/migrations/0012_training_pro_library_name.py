"""
Training T3: person.training_pro_library now opens Pro PROGRAMS too, so its
name on /pricing and in the upgrade sheet is "Pro drills, routines &
programs" (was "Pro drills & Goatza routines").

``seed_catalog`` never overwrites a row, so catalog.py's new name reaches
only a fresh database. This changes the Feature's name only while it is still
exactly the old seeded name: a founder's edit in the admin is kept. A missing
row is left missing. The reverse puts the old name back, only while the name
is still exactly the new one (the 0008 technique).

update() sends no signals, so the cached catalog (and with it
/public/billing/plans) is cleared here. A name decides no Pro badge, so there
is no badge sync.
"""

from django.db import migrations

KEY = "person.training_pro_library"
OLD_NAME = "Pro drills & Goatza routines"
NEW_NAME = "Pro drills, routines & programs"


def _changed():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def _rename(apps, old, new):
    Feature = apps.get_model("billing", "Feature")
    changed = Feature.objects.filter(key=KEY, name=old).update(name=new)
    if changed:
        _changed()
    return changed


def rename(apps, schema_editor):
    return _rename(apps, OLD_NAME, NEW_NAME)


def rename_back(apps, schema_editor):
    return _rename(apps, NEW_NAME, OLD_NAME)


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0011_training_features"),
    ]

    operations = [
        migrations.RunPython(rename, rename_back),
    ]
