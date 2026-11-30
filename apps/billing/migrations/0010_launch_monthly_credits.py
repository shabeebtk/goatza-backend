"""
Pro Phase 4B: "Boost credits every month" leaves "Soon" on /pricing, for
people (person.monthly_credits) and organizations (org.monthly_credits).
Boosts are what credits pay for, so the monthly credits Pro brings now have a
use.

``is_available`` has no effect on a LIMIT's number (the resolution reads it for
switches only), so this changes what pricing shows and nobody's entitlement.
Only rows still marked unavailable change; a missing row is left missing. The
reverse puts "Soon" back.

update() sends no signals, so the cached catalog (and /public/billing/plans)
is cleared here, as 0003 / 0007 / 0008 do. Nothing decides a Pro badge, so
there is no badge sync.
"""

from django.db import migrations

KEYS = ("person.monthly_credits", "org.monthly_credits")


def _changed():
    from apps.billing.signals import catalog_changed

    catalog_changed(badges=False)


def launch(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")
    changed = Feature.objects.filter(key__in=KEYS, is_available=False).update(
        is_available=True
    )
    if changed:
        _changed()


def unlaunch(apps, schema_editor):
    Feature = apps.get_model("billing", "Feature")
    changed = Feature.objects.filter(key__in=KEYS, is_available=True).update(
        is_available=False
    )
    if changed:
        _changed()


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0009_plan_kind_and_credits_switches"),
    ]

    operations = [
        migrations.RunPython(launch, unlaunch),
    ]
