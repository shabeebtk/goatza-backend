"""
Delete the admin connector's expired OAuth codes, and tokens whose refresh
token expired more than 7 days ago (a revoked token goes the same way once
its refresh date has passed).

Beat runs it daily at 04:30 IST (``admin_mcp.cleanup_oauth``); this is the
Render Cron fallback and the by-hand run:

    python manage.py cleanup_oauth

IDEMPOTENT: a second run finds nothing past either cut-off.
"""

from django.core.management.base import BaseCommand

from apps.admin_mcp.services import oauth_service


class Command(BaseCommand):
    help = "Delete expired admin-connector OAuth codes and long-dead tokens."

    def handle(self, *args, **options):
        counts = oauth_service.cleanup()
        self.stdout.write(self.style.SUCCESS(
            f"OAuth codes deleted: {counts['codes']}; tokens deleted: {counts['tokens']}"
        ))
