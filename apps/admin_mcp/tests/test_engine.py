"""
The engine: run_query's rules, run_script's preview / commit, the guards, the
recorder, the timeout, and one Run row per call.
"""

import dataclasses
import json
from unittest.mock import MagicMock

from django.test import override_settings

from apps.admin_mcp.engine.guards import Blocked
from apps.admin_mcp.engine.query import QueryError, run_query
from apps.admin_mcp.engine.script import execute_script
from apps.admin_mcp.models import BlockRule, Run, SavedReport
from apps.admin_mcp.tests.base import (
    FAKE_R2,
    AdminMcpTestCase,
    ToolCallTestCase,
    call,
    make_user,
)
from apps.admin_mcp.tools.base import REGISTRY


def script(code, *, commit=False, user=None, timeout=None):
    from apps.admin_mcp.engine import recorder

    recorder.install()
    return execute_script(code, commit=commit, user=user, timeout=timeout)


class RunQueryTests(AdminMcpTestCase):

    def test_writes_are_refused(self):
        for sql in ("delete from admin_mcp_savedreport", "update accounts_user set username = 'x'",
                    "insert into admin_mcp_savedreport (id) values (gen_random_uuid())"):
            with self.assertRaises(QueryError, msg=sql):
                run_query(sql)

    def test_a_writing_cte_is_refused(self):
        with self.assertRaises(Blocked):
            run_query("with gone as (delete from admin_mcp_savedreport returning id) select * from gone")

    def test_chained_statements_are_refused(self):
        with self.assertRaisesMessage(QueryError, "One statement at a time"):
            run_query("select 1; select 2")

    def test_a_trailing_semicolon_is_fine(self):
        self.assertEqual(run_query("select 1;")["rows"], [[1]])

    def test_it_truncates_and_says_so(self):
        result = run_query("select generate_series(1, 10) as n", limit=3)
        self.assertEqual(result["rows"], [[1], [2], [3]])
        self.assertEqual(result["row_count"], 3)
        self.assertTrue(result["truncated"])
        self.assertFalse(run_query("select 1", limit=3)["truncated"])

    def test_values_come_back_json_safe(self):
        result = run_query(
            "select now() as at, 1.50::numeric as price, gen_random_uuid() as id, "
            "date '2026-01-02' as day, interval '90 seconds' as gap"
        )
        row = result["rows"][0]
        json.dumps(result)  # no exception
        self.assertIsInstance(row[0], str)
        self.assertEqual(row[1], "1.50")
        self.assertEqual(len(row[2]), 36)
        self.assertEqual(row[3], "2026-01-02")
        self.assertEqual(row[4], 90.0)

    def test_params(self):
        self.assertEqual(run_query("select %(a)s::int + 1", {"a": 41})["rows"], [[42]])

    def test_a_hidden_table_is_never_read(self):
        BlockRule.objects.create(target="support.ProblemReport", mode="hidden")
        with self.assertRaisesMessage(Blocked, "hidden"):
            run_query("select count(*) from problem_reports")


class ScriptTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.staff = make_user("ops", allowed=True)

    def test_preview_runs_everything_and_saves_nothing(self):
        result = script(
            "R = M('admin_mcp.SavedReport')\n"
            "R.objects.create(name='a', title='A', sql='select 1')\n"
            "R.objects.create(name='b', title='B', sql='select 2')\n"
            "print('made', R.objects.count())\n"
            "result = R.objects.count()\n",
            user=self.staff,
        )
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["mode"], "preview")
        self.assertEqual(result["result"], 2)
        self.assertIn("made 2", result["output"])
        self.assertEqual(result["effects"]["rows_written"], {"admin_mcp_savedreport": 2})
        self.assertFalse(SavedReport.objects.exists())

    def test_commit_saves(self):
        result = script(
            "M('admin_mcp.SavedReport').objects.create(name='kept', title='K', sql='select 1')",
            commit=True, user=self.staff,
        )
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["mode"], "commit")
        self.assertTrue(SavedReport.objects.filter(name="kept").exists())

    @override_settings(**FAKE_R2)
    def test_preview_records_what_would_go_out(self):
        from apps.notifications.services.fcm_service import FCMService  # noqa: F401  (wrapped by install)

        result = script(
            "import requests\n"
            "from django.db import transaction\n"
            "from apps.notifications.services.fcm_service import FCMService\n"
            "from services.storage.factory import get_storage_service\n"
            "requests.post('https://api.resend.com/emails', json={'to': ['player@example.com'], 'subject': 'Hello'})\n"
            "FCMService.send_to_user(M('accounts.User').objects.first(), {'type': 'test', 'title': 'Hi'})\n"
            "get_storage_service().delete_file('users/x/y.jpg')\n"
            "def later():\n"
            "    pass\n"
            "transaction.on_commit(later)\n",
            user=self.staff,
        )
        self.assertEqual(result["status"], "ok", result)
        effects = result["effects"]
        self.assertEqual(effects["emails"][0]["subject"], "Hello")
        self.assertNotIn("player@example.com", json.dumps(effects["emails"]))  # masked
        self.assertEqual(effects["push"][0]["title"], "Hi")
        self.assertEqual(effects["storage"], [{"op": "delete", "key": "users/x/y.jpg"}])
        self.assertEqual(len(effects["on_commit"]), 1)
        self.assertIn("later", effects["on_commit"][0])

    def test_transaction_calls_raise(self):
        for line in ("transaction.commit()", "transaction.rollback()", "transaction.set_autocommit(True)"):
            result = script(f"from django.db import transaction\n{line}\n", user=self.staff)
            self.assertEqual(result["status"], "error", line)
            self.assertIn("transaction", result["error"].lower(), line)

    def test_raw_commit_sql_is_blocked(self):
        result = script(
            "from django.db import connection\n"
            "with connection.cursor() as c:\n"
            "    c.execute('COMMIT')\n",
            user=self.staff,
        )
        self.assertEqual(result["status"], "blocked")

    def test_a_long_script_times_out(self):
        result = script("while True:\n    pass\n", timeout=1, user=self.staff)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("1 seconds", result["error"])

    def test_ddl_is_refused(self):
        result = script(
            "from django.db import connection\n"
            "with connection.cursor() as c:\n"
            "    c.execute('create table zz_admin_mcp (id int)')\n",
            commit=True, user=self.staff,
        )
        self.assertEqual(result["status"], "blocked")
        self.assertIn("migrations", result["error"])

    def test_read_only_blocks_every_kind_of_write(self):
        BlockRule.objects.create(target="support.ProblemReport", mode="read_only")
        attempts = {
            "update": "M('support.ProblemReport').objects.update(description='x')",
            "raw": (
                "from django.db import connection\n"
                "with connection.cursor() as c:\n"
                "    c.execute(\"update problem_reports set description = 'x'\")"
            ),
            "delete": "M('support.ProblemReport').objects.all().delete()",
        }
        for label, code in attempts.items():
            result = script(code, commit=True, user=self.staff)
            self.assertEqual(result["status"], "blocked", label)
            self.assertIn("read-only", result["error"], label)
        # Reading is still fine.
        self.assertEqual(script("result = M('support.ProblemReport').objects.count()")["status"], "ok")

    def test_hidden_blocks_reads_too(self):
        BlockRule.objects.create(target="support.ProblemReport", mode="hidden")
        result = script("result = M('support.ProblemReport').objects.count()", user=self.staff)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("hidden", result["error"])

    def test_a_script_error_has_the_scripts_own_traceback(self):
        result = script("x = 1\ny = x / 0\n", user=self.staff)
        self.assertEqual(result["status"], "error")
        self.assertIn("ZeroDivisionError", result["error"])
        self.assertIn("line 2", result["traceback"])

    def test_the_built_in_rules_protect_the_connector(self):
        result = script("M('admin_mcp.Run').objects.all().delete()", commit=True, user=self.staff)
        self.assertEqual(result["status"], "blocked")
        result = script("result = M('admin_mcp.OAuthToken').objects.count()", user=self.staff)
        self.assertEqual(result["status"], "blocked")


class ListModelsTests(AdminMcpTestCase):

    def test_a_hidden_model_is_not_listed(self):
        staff = make_user("ops", allowed=True)
        handler = REGISTRY["list_models"].handler
        before = handler(call(staff, app="support")).payload
        names = [m["model"] for a in before["apps"] for m in a["models"]]
        self.assertIn("support.ProblemReport", names)

        BlockRule.objects.create(target="support.ProblemReport", mode="hidden")
        after = handler(call(staff)).payload
        names = [m["model"] for a in after["apps"] for m in a["models"]]
        self.assertNotIn("support.ProblemReport", names)
        self.assertIn("accounts.User", names)

    def test_describe_model_refuses_a_hidden_one(self):
        from apps.admin_mcp.tools.base import ToolError

        staff = make_user("ops", allowed=True)
        BlockRule.objects.create(target="support.ProblemReport", mode="hidden")
        with self.assertRaisesMessage(ToolError, "hidden"):
            REGISTRY["describe_model"].handler(call(staff, model="support.ProblemReport"))


class RunRowTests(ToolCallTestCase):

    def setUp(self):
        super().setUp()
        self.staff = make_user("ops", allowed=True)

    def test_every_call_is_audited_blocked_ones_included(self):
        outcome, text = self.run_tool(self.staff, "run_query", sql="select 1")
        self.assertTrue(text.startswith("[LOCAL]\n"))
        self.run_tool(self.staff, "run_query", sql="select * from admin_mcp_oauthtoken")
        self.run_tool(self.staff, "run_script", code="result = 1", note="check")
        self.run_tool(self.staff, "run_query", bogus=True)
        self.run_tool(self.staff, "no_such_tool")
        rows = list(Run.objects.order_by("created_at").values_list("tool", "mode", "status"))
        self.assertEqual(rows, [
            ("run_query", "read", "ok"),
            ("run_query", "read", "blocked"),
            ("run_script", "preview", "ok"),
            ("run_query", "read", "error"),
            ("no_such_tool", "read", "error"),
        ])
        script_run = Run.objects.get(tool="run_script")
        self.assertEqual(script_run.code, "result = 1")
        self.assertNotIn("code", script_run.args)
        self.assertEqual(script_run.args["note"], "check")
        self.assertEqual(script_run.user_id, self.staff.pk)
        self.assertEqual(script_run.env_label, "local")

    def test_a_person_without_the_permission_is_refused_and_audited(self):
        helper = make_user("helper", staff=True)
        outcome, text = self.run_tool(helper, "run_query", sql="select 1")
        self.assertTrue(outcome.is_error)
        self.assertIn("can't use the admin connector", text)
        self.assertEqual(Run.objects.get().status, "error")

    def test_a_commit_is_recorded_as_a_commit(self):
        outcome, _ = self.run_tool(
            self.staff, "run_script",
            code="M('admin_mcp.SavedReport').objects.create(name='x1', title='X', sql='select 1')",
            commit=True,
        )
        self.assertEqual(outcome.status, "ok")
        run = Run.objects.get()
        self.assertEqual(run.mode, "commit")
        self.assertEqual(run.effects["rows_written"], {"admin_mcp_savedreport": 1})
        self.assertTrue(SavedReport.objects.filter(name="x1").exists())

    def test_the_audit_survives_a_failing_tool(self):
        broken = MagicMock(side_effect=RuntimeError("boom"))
        from apps.admin_mcp.tools import base

        original = base.REGISTRY["list_reports"]
        base.REGISTRY["list_reports"] = dataclasses.replace(original, handler=broken)
        try:
            outcome, text = self.run_tool(self.staff, "list_reports")
        finally:
            base.REGISTRY["list_reports"] = original
        self.assertTrue(outcome.is_error)
        self.assertIn("RuntimeError: boom", text)
        self.assertEqual(Run.objects.get().status, "error")
