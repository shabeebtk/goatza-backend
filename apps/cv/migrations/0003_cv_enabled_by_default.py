"""
The Sports CV is ON by default for every player.

Two steps. The column default flips to True for rows made from now on, and
every EXISTING row is switched on. Before this the CV was an explicit opt-in,
and a player who never found the settings screen shared a link that answered
"This CV isn't available". The product decision was "on for everyone", so the
backfill turns on rows that were off too: we cannot tell "never got round to
it" from "turned it off on purpose", and the CV only shows while the profile
is public anyway (cv.selectors.cv_selectors.get_cv_user).

``show_contact`` is NOT touched: the phone number stays off unless its owner
switches it on (safeguarding).

The reverse undoes only the column default. Which rows were off before the
backfill is not recorded anywhere, so it cannot be put back.
"""

from django.db import migrations, models


def enable_every_cv(apps, schema_editor):
    PlayerCVSettings = apps.get_model("cv", "PlayerCVSettings")
    PlayerCVSettings.objects.filter(is_enabled=False).update(is_enabled=True)


class Migration(migrations.Migration):

    dependencies = [
        ('cv', '0002_cv_designs'),
    ]

    operations = [
        migrations.AlterField(
            model_name='playercvsettings',
            name='is_enabled',
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(enable_every_cv, migrations.RunPython.noop),
    ]
