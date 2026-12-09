"""
The account purge and the admin connector: a purged account's OAuth codes and
tokens go; its audit rows (Run) stay, no longer naming it.
"""

from django.utils import timezone

from apps.accounts.management.commands.purge_deleted_accounts import Command
from apps.accounts.models import User
from apps.admin_mcp.engine.audit import record_run
from apps.admin_mcp.models import InboxItem, OAuthAuthCode, OAuthToken, Run, SavedReport
from apps.admin_mcp.services import oauth_service
from apps.admin_mcp.tests.base import (
    PUBLIC_URL,
    REDIRECT_URI,
    AdminMcpTestCase,
    issue_tokens,
    make_client,
    make_inbox_item,
    make_user,
    pkce_pair,
)


class PurgeTests(AdminMcpTestCase):

    def test_oauth_rows_go_and_runs_stay_without_the_user(self):
        leaving = make_user("leaving", allowed=True)
        staying = make_user("staying", allowed=True)
        client = make_client()
        issue_tokens(leaving, client)
        issue_tokens(staying, client)
        _verifier, challenge = pkce_pair()
        oauth_service.create_code(
            client=client, user=leaving, redirect_uri=REDIRECT_URI,
            code_challenge=challenge, scope="admin", resource=PUBLIC_URL,
        )
        for user in (leaving, staying):
            record_run(tool="run_query", user=user, client_name="tests", mode="read", status="ok",
                       args={"sql": "select 1"}, code="", output="1", effects={}, duration_ms=3)
        item = make_inbox_item(uploaded_by=leaving)
        report = SavedReport.objects.create(name="mine", title="Mine", sql="select 1", created_by=leaving)
        User.objects.filter(pk=leaving.pk).update(is_active=False, deletion_requested_at=timezone.now())
        leaving.refresh_from_db()

        counts = Command()._purge(leaving)

        self.assertEqual(counts["admin_mcp_tokens"], 1)
        self.assertGreaterEqual(counts["admin_mcp_codes"], 1)
        self.assertEqual(counts["admin_mcp_runs"], 1)
        self.assertFalse(OAuthToken.objects.filter(user=leaving).exists())
        self.assertFalse(OAuthAuthCode.objects.filter(user=leaving).exists())
        self.assertTrue(OAuthToken.objects.filter(user=staying).exists())
        self.assertEqual(Run.objects.count(), 2)
        self.assertEqual(Run.objects.filter(user__isnull=True).count(), 1)
        self.assertEqual(Run.objects.get(user__isnull=True).args, {"sql": "select 1"})
        self.assertTrue(Run.objects.filter(user=staying).exists())
        self.assertTrue(OAuthAuthCode.objects.filter(user=staying).exists())
        # What they added to the inbox and the reports is Goatza's: kept, detached.
        self.assertEqual(counts["admin_mcp_authored"], 2)
        self.assertIsNone(InboxItem.objects.get(pk=item.pk).uploaded_by)
        self.assertIsNone(SavedReport.objects.get(pk=report.pk).created_by)

    def test_a_hard_deleted_user_leaves_the_runs_too(self):
        gone = make_user("gone", allowed=True)
        record_run(tool="guide", user=gone, client_name="tests", mode="read", status="ok",
                   args={}, code="", output="", effects={}, duration_ms=1)

        gone.delete()

        self.assertIsNone(Run.objects.get().user)
