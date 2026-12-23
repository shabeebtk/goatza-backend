"""
Give the badge_earned rows written before per-run grouping a group_key, so the
list shows the badges one save moved as ONE row, as it does for new rows.

New rows get ``badges:<user>:<run uuid>`` from BadgeService._notify. Old rows
never recorded which run wrote them, so the run is inferred from time: one
evaluation writes its rows within milliseconds of each other (one loop, right
after commit), and two saves by the same player are seconds to days apart.
Per recipient, oldest first, a row within 60 seconds of the PREVIOUS row joins
its group; a longer gap starts a new one, keyed ``badges:<user>:<first row id>``.
A chain, not a window from the group's first row: a run is one burst, however
many rows it wrote.

Idempotent: only rows with a blank group_key are read or written, so a second
run changes nothing. The reverse is a no-op: a key on an old row is harmless
to the code before this change (it only ever read group_key to group).
"""

from datetime import timedelta

from django.db import migrations

# A gap above this between two rows of the same player starts a new group.
SAME_RUN_GAP = timedelta(seconds=60)

# Rows per fetch from the server-side cursor, and per UPDATE.
CHUNK_SIZE = 2000
BATCH_SIZE = 500


def group_old_badge_rows(apps, schema_editor):
    Notification = apps.get_model("notifications", "Notification")

    rows = (
        Notification.objects
        .filter(type="badge_earned", group_key="", recipient_user__isnull=False)
        .order_by("recipient_user_id", "created_at", "id")
        .only("id", "recipient_user_id", "created_at")
    )

    pending = []
    recipient_id = None
    previous_at = None
    group_key = ""

    for row in rows.iterator(chunk_size=CHUNK_SIZE):
        if (
            row.recipient_user_id != recipient_id
            or row.created_at - previous_at > SAME_RUN_GAP
        ):
            recipient_id = row.recipient_user_id
            group_key = f"badges:{recipient_id}:{row.id}"
        previous_at = row.created_at

        row.group_key = group_key
        pending.append(row)
        if len(pending) >= BATCH_SIZE:
            Notification.objects.bulk_update(pending, ["group_key"], batch_size=BATCH_SIZE)
            pending = []

    if pending:
        Notification.objects.bulk_update(pending, ["group_key"], batch_size=BATCH_SIZE)


class Migration(migrations.Migration):

    dependencies = [
        ("notifications", "0024_alter_notification_type"),
    ]

    operations = [
        migrations.RunPython(
            group_old_badge_rows, migrations.RunPython.noop, elidable=True
        ),
    ]
