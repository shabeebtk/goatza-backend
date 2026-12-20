"""
Two fills for rows that were there before 0003:

  * every match photo stored on the entry's own ``photo_url`` /
    ``photo_public_id`` becomes its one MatchPhoto (order 0). The old columns
    stay, mirrored from the first photo, so nothing is deleted here;
  * ``name_singular`` on the stat catalog's known names ("Goals" → "Goal"),
    where it is still blank. ``seed_match_stat_fields`` does the same.

Safe to run again: an entry that has a photo row already is skipped. The
reverse does nothing: 0003's reverse drops the table and the column.
"""

from django.db import migrations

BATCH = 500


def _copy_photos(apps):
    MatchEntry = apps.get_model("matches", "MatchEntry")
    MatchPhoto = apps.get_model("matches", "MatchPhoto")

    # Deleted entries too: deleting one queues its photo's object, and a row
    # kept for the record should read the same as before.
    rows = (
        MatchEntry.objects
        .exclude(photo_url="")
        .filter(photos__isnull=True)
        .values_list("id", "photo_url", "photo_public_id")
    )
    batch = []
    for entry_id, url, public_id in rows.iterator(chunk_size=BATCH):
        batch.append(MatchPhoto(
            match_entry_id=entry_id, url=url, public_id=public_id or "", order=0
        ))
        if len(batch) >= BATCH:
            MatchPhoto.objects.bulk_create(batch)
            batch = []
    MatchPhoto.objects.bulk_create(batch)


def _fill_singulars(apps):
    from apps.matches.management.commands.seed_match_stat_fields import SINGULARS

    SportMatchStatField = apps.get_model("matches", "SportMatchStatField")
    for name, singular in SINGULARS.items():
        SportMatchStatField.objects.filter(name=name, name_singular="").update(
            name_singular=singular
        )


def fill(apps, schema_editor):
    _copy_photos(apps)
    _fill_singulars(apps)


class Migration(migrations.Migration):

    dependencies = [
        ("matches", "0003_match_upgrade"),
    ]

    operations = [
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
