"""
Sweep the admin connector's media inbox: unused uploads older than 7 days
lose their objects and rows; used rows older than 30 days are deleted (their
objects were deleted when they were used).

Beat runs it daily at 04:40 IST (``admin_mcp.sweep_inbox``); this is the
Render Cron fallback and the by-hand run:

    python manage.py sweep_admin_inbox

IDEMPOTENT: a second run finds nothing past either cut-off.
"""

from django.core.management.base import BaseCommand

from apps.admin_mcp.services import inbox_service


class Command(BaseCommand):
    help = "Delete old admin-inbox uploads (unused > 7 days) and used rows (> 30 days)."

    def handle(self, *args, **options):
        counts = inbox_service.sweep()
        self.stdout.write(self.style.SUCCESS(
            f"Unused items deleted: {counts['unused_deleted']}; "
            f"used rows deleted: {counts['used_rows_deleted']}"
        ))
