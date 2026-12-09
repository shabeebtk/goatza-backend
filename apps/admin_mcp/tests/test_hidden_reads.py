"""
Every read path outside the engine honours a hidden BlockRule: the inbox
tools, the saved reports, the audit log and the export download. (The daily
summary and post_trials' duplicate check are tested beside their tools.)
"""

from django.test import Client

from apps.admin_mcp.engine.guards import Blocked
from apps.admin_mcp.models import BlockRule, Run, SavedReport
from apps.admin_mcp.tests.base import AdminMcpTestCase, ToolCallTestCase, call, make_inbox_item, make_user
from apps.admin_mcp.tools.base import REGISTRY


def handler(name):
    return REGISTRY[name].handler


def hide(target):
    BlockRule.objects.create(target=target, mode="hidden")


class HiddenReadPathTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)

    def test_the_inbox_tools_refuse_a_hidden_inbox(self):
        item = make_inbox_item()
        self.assertEqual(handler("list_inbox")(call(self.ops)).payload["count"], 1)

        hide("admin_mcp.InboxItem")

        for name, args in (("list_inbox", {}), ("view_inbox", {"ids": [item.short_id]})):
            with self.subTest(name):
                with self.assertRaisesMessage(Blocked, "Blocked: admin_mcp.InboxItem is hidden from the connector."):
                    handler(name)(call(self.ops, **args))

    def test_a_read_only_inbox_is_still_listed(self):
        make_inbox_item()
        BlockRule.objects.create(target="admin_mcp.InboxItem", mode="read_only")

        self.assertEqual(handler("list_inbox")(call(self.ops)).payload["count"], 1)

    def test_saved_reports_refuse_a_hidden_report_table(self):
        SavedReport.objects.create(name="users", title="Users", sql="select count(*) as n from accounts_user")
        hide("admin_mcp.SavedReport")

        with self.assertRaisesMessage(Blocked, "admin_mcp.SavedReport is hidden"):
            handler("list_reports")(call(self.ops))
        with self.assertRaisesMessage(Blocked, "admin_mcp.SavedReport is hidden"):
            handler("run_report")(call(self.ops, name="users"))

    def test_a_report_that_reads_a_hidden_table_is_refused(self):
        SavedReport.objects.create(name="tickets", title="Tickets",
                                   sql="select count(*) as n from problem_reports")
        hide("support.*")

        with self.assertRaisesMessage(Blocked, "support.* is hidden"):
            handler("run_report")(call(self.ops, name="tickets"))
        # The report itself is still listed: only its data is hidden.
        self.assertEqual([r["name"] for r in handler("list_reports")(call(self.ops)).payload["reports"]], ["tickets"])

    def test_the_audit_log_tools_refuse_a_hidden_log(self):
        run = Run.objects.create(tool="guide", mode="read", status="ok", env_label="local")
        hide("admin_mcp.Run")

        with self.assertRaisesMessage(Blocked, "admin_mcp.Run is hidden"):
            handler("list_runs")(call(self.ops))
        with self.assertRaisesMessage(Blocked, "admin_mcp.Run is hidden"):
            handler("get_run")(call(self.ops, id=str(run.pk)))


class HiddenReadAnswerTests(ToolCallTestCase):
    """Through execute_tool_sync: a "blocked" answer and its Run row."""

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)

    def test_a_blocked_read_is_answered_and_audited(self):
        hide("admin_mcp.InboxItem")

        outcome, text = self.run_tool(self.ops, "list_inbox")

        self.assertEqual(outcome.status, "blocked")
        self.assertIn("admin_mcp.InboxItem is hidden from the connector", text)
        self.assertEqual(Run.objects.get(tool="list_inbox").status, "blocked")

    def test_export_csv_refuses_a_hidden_table(self):
        hide("support.*")

        outcome, text = self.run_tool(self.ops, "export_csv", sql="select id from problem_reports")

        self.assertEqual(outcome.status, "blocked")
        self.assertIn("support.* is hidden", text)

    def test_an_export_link_dies_when_its_table_is_hidden_later(self):
        outcome, _ = self.run_tool(self.ops, "export_csv", sql="select id from problem_reports")
        url = outcome.payload["url"]
        path = url.split("http://localhost", 1)[1]
        self.assertEqual(Client().get(path).status_code, 200)

        hide("support.ProblemReport")

        with self.assertLogs("apps.admin_mcp.views.export", level="WARNING") as logs:
            response = Client().get(path)
        self.assertEqual(response.status_code, 404)
        self.assertIn("Blocked", logs.output[0])
