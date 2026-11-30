"""
Seed the credit packs and the two monthly credits plans (``Plan.kind``
"credits"), each with one monthly INR price.

``apps.credits.catalog.seed_credits`` over the historical models: it creates
only what is missing and never overwrites a row someone edited. The way back
deletes only what is still EXACTLY as seeded and that nothing points at
(``unseed_credits``).

bulk_create sends no signals, so billing's cached catalog (and with it
/public/billing/plans) is cleared here, as billing 0003 / 0007 / 0008 do.
Nothing gives anyone credits until ``credits_open`` is switched on, and a
credits plan never gives a plan or the badge, so there is no badge sync.
"""

from django.db import migrations

from apps.credits.catalog import seed_credits, unseed_credits


def _models(apps):
    return (
        apps.get_model("credits", "CreditPack"),
        apps.get_model("billing", "Plan"),
        apps.get_model("billing", "PlanPrice"),
    )


def _changed(counts):
    if any(counts.values()):
        from apps.billing.signals import catalog_changed

        catalog_changed(badges=False)


def seed(apps, schema_editor):
    _changed(seed_credits(*_models(apps)))


def unseed(apps, schema_editor):
    _changed(unseed_credits(*_models(apps)))


class Migration(migrations.Migration):

    dependencies = [
        ("credits", "0001_initial"),
        ("billing", "0009_plan_kind_and_credits_switches"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
