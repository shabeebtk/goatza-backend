"""
Saved reports, the daily summary and CSV export links.
"""

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.admin_mcp.models import BlockRule, Run, SavedReport
from apps.admin_mcp.tests.base import AdminMcpTestCase, ToolCallTestCase, call, make_user
from apps.admin_mcp.tools.base import REGISTRY, ToolError
from apps.admin_mcp.tools.reports import IST, build_daily_summary


def handler(name):
    return REGISTRY[name].handler


class SaveReportTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)

    def save(self, **args):
        return handler("save_report")(call(self.ops, **args)).payload

    def test_a_preview_test_runs_it_and_saves_nothing(self):
        out = self.save(name="players-since", title="Players since",
                        sql="select username from accounts_user where created_at >= %(since)s order by 1")

        self.assertEqual(out["status"], "ok", out)
        self.assertEqual(out["mode"], "preview")
        self.assertEqual(out["params"], ["since"])
        self.assertEqual(out["test_run"]["columns"], ["username"])
        self.assertEqual(out["test_run"]["rows"], [])  # since = NULL matches nothing
        self.assertEqual(out["report"], {"name": "players-since", "created": True})
        self.assertFalse(SavedReport.objects.exists())

    def test_a_commit_saves_and_a_second_one_updates_by_name(self):
        first = self.save(name="users", title="Users", sql="select count(*) from accounts_user", commit=True)
        again = self.save(name="users", title="All users", sql="select count(*) as n from accounts_user;",
                          description="Everyone", commit=True)

        self.assertEqual(first["report"], {"name": "users", "created": True})
        self.assertEqual(again["report"], {"name": "users", "created": False})
        report = SavedReport.objects.get()
        self.assertEqual((report.title, report.description), ("All users", "Everyone"))
        self.assertEqual(report.sql, "select count(*) as n from accounts_user")
        self.assertEqual(report.created_by, self.ops)

    def test_refusals(self):
        cases = [
            ({"name": "Has Spaces", "sql": "select 1"}, "lowercase"),
            ({"name": "ok", "sql": "delete from accounts_user"}, ""),
            ({"name": "ok", "sql": "select 1; select 2"}, "One statement"),
            ({"name": "ok", "sql": "select * from no_such_table"}, "no_such_table"),
        ]
        for args, message in cases:
            with self.subTest(args["sql"]):
                with self.assertRaises(ToolError) as caught:
                    self.save(title="T", **args)
                self.assertIn(message, str(caught.exception))
        self.assertFalse(SavedReport.objects.exists())


class RunReportTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        SavedReport.objects.create(
            name="named", title="Named user",
            sql="select username from accounts_user where username = %(who)s",
        )

    def test_list_and_run(self):
        listed = handler("list_reports")(call(self.ops)).payload["reports"]
        out = handler("run_report")(call(self.ops, name="named", params={"who": "ops"})).payload

        self.assertEqual([(r["name"], r["params"]) for r in listed], [("named", ["who"])])
        self.assertEqual(out["report"], "named")
        self.assertEqual(out["rows"], [["ops"]])

    def test_params_are_checked(self):
        with self.assertRaisesMessage(ToolError, "Missing params: who."):
            handler("run_report")(call(self.ops, name="named"))
        with self.assertRaisesMessage(ToolError, 'No saved report "nope"'):
            handler("run_report")(call(self.ops, name="nope"))

    def test_a_saved_report_is_held_to_the_query_rules(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            SavedReport.objects.create(name="bad", title="Bad", sql="update accounts_user set username = 'x'")


class DailySummaryTests(AdminMcpTestCase):

    KEYS = [
        "new_players", "new_orgs_club", "new_orgs_team", "new_orgs_academy", "new_posts",
        "new_highlights", "trials_published", "applications", "enquiries", "training_sessions",
        "challenges_joined", "challenges_completed", "pro_started", "pro_cancelled",
        "credit_purchases", "credit_purchase_amount_inr", "failed_payments", "failed_media_jobs",
        "open_moderation_reports", "open_support_tickets",
    ]

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)

    def test_the_shape_and_the_query_ceiling(self):
        from apps.accounts.models import User

        today = timezone.now().astimezone(IST).date()
        make_user("newplayer1")
        make_user("newplayer2")
        old = make_user("oldplayer")
        User.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=1, hours=12))

        with CaptureQueriesContext(connection) as queries:
            out = handler("daily_summary")(call(self.ops, date=today.isoformat(), days=1)).payload

        self.assertLessEqual(len(queries), 30, [q["sql"][:80] for q in queries])
        self.assertEqual([m["key"] for m in out["metrics"]], self.KEYS)
        self.assertEqual(out["period"], {"from": today.isoformat(), "to": today.isoformat(), "timezone": "Asia/Kolkata"})
        yesterday = (today - timedelta(days=1)).isoformat()
        self.assertEqual(out["previous_period"], {"from": yesterday, "to": yesterday})
        players = next(m for m in out["metrics"] if m["key"] == "new_players")
        expected_today = User.objects.filter(
            role="player", created_at__gte=timezone.now().astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        ).count()
        self.assertEqual(players["value"], expected_today)
        self.assertGreaterEqual(players["value"], 3)  # ops + the two new players
        self.assertEqual(players["delta"], players["value"] - players["previous"])
        snapshot = next(m for m in out["metrics"] if m["key"] == "open_support_tickets")
        self.assertIsNone(snapshot["previous"])
        self.assertIsNone(snapshot["delta"])

    def summary(self):
        today = timezone.now().astimezone(IST).date()
        return handler("daily_summary")(call(self.ops, date=today.isoformat(), days=1)).payload

    def test_with_no_rules_every_metric_is_there(self):
        out = self.summary()

        self.assertEqual([m["key"] for m in out["metrics"]], self.KEYS)
        self.assertEqual(out["hidden"], [])
        self.assertNotIn("hidden_note", out)

    def test_hidden_credits_are_left_out_and_listed(self):
        BlockRule.objects.create(target="credits.*", mode="hidden")

        with CaptureQueriesContext(connection) as queries:
            out = self.summary()

        credit_keys = ["credit_purchases", "credit_purchase_amount_inr"]
        self.assertEqual(out["hidden"], credit_keys)
        self.assertEqual([m["key"] for m in out["metrics"]], [k for k in self.KEYS if k not in credit_keys])
        self.assertEqual(out["hidden_note"], "A block rule hides the tables behind these metrics, so they are left out.")
        # The refused statement never reached Postgres.
        self.assertFalse(any("credits_creditpurchase" in (q.get("sql") or "") for q in queries))

    def test_a_hidden_model_that_one_metric_joins_hides_only_that_metric(self):
        BlockRule.objects.create(target="billing.Plan", mode="hidden")  # Pro joins plans

        out = self.summary()

        self.assertEqual(out["hidden"], ["pro_started", "pro_cancelled"])
        self.assertIn("failed_payments", [m["key"] for m in out["metrics"]])

    def test_a_read_only_rule_changes_nothing(self):
        BlockRule.objects.create(target="credits.*", mode="read_only")

        out = self.summary()

        self.assertEqual([m["key"] for m in out["metrics"]], self.KEYS)
        self.assertEqual(out["hidden"], [])

    def test_a_week(self):
        summary = build_daily_summary(timezone.now().astimezone(IST).date(), 7)
        start = timezone.now().astimezone(IST).date() - timedelta(days=6)
        self.assertEqual(summary["period"]["from"], start.isoformat())

    def test_a_bad_date(self):
        with self.assertRaisesMessage(ToolError, "date must be YYYY-MM-DD."):
            handler("daily_summary")(call(self.ops, date="9 Dec"))


def body_of(response):
    async def collect():
        return b"".join([chunk async for chunk in response.streaming_content])

    return asyncio.run(collect())


class ExportTests(ToolCallTestCase):

    def setUp(self):
        super().setUp()
        self.ops = make_user("ops", allowed=True)
        make_user("zed")

    def export(self, **args):
        outcome, text = self.run_tool(self.ops, "export_csv", **args)
        self.assertFalse(outcome.is_error, text)
        return outcome.payload

    def get(self, url):
        path = url.split("http://localhost", 1)[1]
        return Client().get(path)

    def test_a_link_downloads_the_csv(self):
        sql = "select username, '=SUM(A1)' as calc, null as empty from accounts_user order by username"
        out = self.export(sql=sql)

        self.assertTrue(out["url"].startswith("http://localhost/admin-mcp/export/"), out["url"])
        self.assertEqual(out["columns"], ["username", "calc", "empty"])
        self.assertEqual(out["max_rows"], 50_000)
        run = Run.objects.get(tool="export_csv")
        self.assertEqual(run.effects["export"]["sql"], sql)

        response = self.get(out["url"])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        today = timezone.now().astimezone(IST).date().isoformat()
        self.assertEqual(response["Content-Disposition"], f'attachment; filename="export-{today}.csv"')
        self.assertEqual(response["Cache-Control"], "no-store")
        lines = body_of(response).decode("utf-8").splitlines()
        self.assertEqual(lines, ["username,calc,empty", "ops,'=SUM(A1),", "zed,'=SUM(A1),"])

    def test_a_saved_report_with_params(self):
        SavedReport.objects.create(name="one-user", title="One",
                                   sql="select username from accounts_user where username = %(who)s")

        out = self.export(report="one-user", params={"who": "ops"})
        response = self.get(out["url"])

        self.assertIn('filename="one-user-', response["Content-Disposition"])
        self.assertEqual(body_of(response).decode().splitlines(), ["username", "ops"])

    def test_an_expired_link_is_a_404(self):
        out = self.export(sql="select 1 as n")
        later = time.time() + 61 * 60

        with patch("django.core.signing.time", SimpleNamespace(time=lambda: later)):
            response = self.get(out["url"])

        self.assertEqual(response.status_code, 404)

    def test_a_tampered_link_is_a_404(self):
        out = self.export(sql="select 1 as n")
        token = out["url"].rsplit("/", 1)[1]
        forged = token[:-3] + ("aaa" if not token.endswith("aaa") else "bbb")

        self.assertEqual(Client().get(f"/admin-mcp/export/{forged}").status_code, 404)
        self.assertEqual(Client().get("/admin-mcp/export/not-a-token").status_code, 404)

    def test_the_link_dies_with_the_askers_access(self):
        out = self.export(sql="select 1 as n")
        self.ops.user_permissions.remove(
            Permission.objects.get(codename="use_admin_mcp", content_type__app_label="admin_mcp")
        )

        self.assertEqual(self.get(out["url"]).status_code, 404)

    def test_the_link_never_reaches_a_log_line(self):
        from core.log_redaction import redact_token_paths

        out = self.export(sql="select 1 as n")
        token = out["url"].rsplit("/", 1)[1]

        line = redact_token_paths(f"Not Found: /admin-mcp/export/{token}")

        self.assertEqual(line, "Not Found: /admin-mcp/export/[redacted]")
        self.assertNotIn(token, redact_token_paths(f'"GET /admin-mcp/export/{token} HTTP/1.1" 200'))

    def test_the_tool_needs_exactly_one_of_sql_or_report(self):
        for args in ({}, {"sql": "select 1", "report": "x"}):
            outcome, text = self.run_tool(self.ops, "export_csv", **args)
            self.assertTrue(outcome.is_error)
            self.assertIn("exactly one of sql or report", text)
        outcome, text = self.run_tool(self.ops, "export_csv", sql="delete from accounts_user")
        self.assertTrue(outcome.is_error)
        self.assertFalse(Run.objects.filter(tool="export_csv", status="ok").exists())
