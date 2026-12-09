"""
/mcp end to end: the real ASGI app (core.asgi.application) over httpx's
ASGITransport. No lifespan is sent — as under Daphne — so every test also
proves the session manager starts lazily on first use.

TransactionTestCase: the bearer check and the tools run on worker threads
with their own connections, which must see the committed user and token.
"""

import asyncio
import json
from datetime import timedelta

import httpx
from django.test import override_settings
from django.utils import timezone

from apps.admin_mcp.models import OAuthToken, Run
from apps.admin_mcp.services import oauth_service
from apps.admin_mcp.tests.base import ToolCallTestCase, issue_tokens, make_user

RESOURCE_HEADER = 'Bearer resource_metadata="http://localhost/.well-known/oauth-protected-resource/mcp"'
WRITE_TOOLS = {"run_script", "post_trials", "import_training_library", "save_report"}


def run(coro):
    return asyncio.run(coro)


async def _post(path, *, token=None, body=None, headers=None):
    from core.asgi import application

    sent = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        sent["Authorization"] = f"Bearer {token}"
    sent.update(headers or {})
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        return await client.post(path, headers=sent, content=json.dumps(body or {}))


async def _get(path):
    from core.asgi import application

    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        return await client.get(path)


def rpc(method, params=None, id_=1):
    message = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        message["params"] = params
    return message


INITIALIZE = rpc("initialize", {
    "protocolVersion": "2025-06-18", "capabilities": {},
    "clientInfo": {"name": "tests", "version": "0"},
})


def tool_text(response):
    result = response.json()["result"]
    return result, result["content"][0]["text"]


class McpAuthTests(ToolCallTestCase):

    def setUp(self):
        super().setUp()
        self.staff = make_user("ops", allowed=True)
        self.tokens = issue_tokens(self.staff)

    def test_no_token_is_401_naming_the_metadata(self):
        response = run(_post("/mcp", body=rpc("tools/list")))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], RESOURCE_HEADER)

    def test_a_bad_token_is_401_invalid_token(self):
        response = run(_post("/mcp", token="nope", body=rpc("tools/list")))
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers["www-authenticate"])
        self.assertIn("resource_metadata=", response.headers["www-authenticate"])

    def test_an_expired_token_is_401(self):
        OAuthToken.objects.update(access_expires_at=timezone.now() - timedelta(seconds=1))
        response = run(_post("/mcp", token=self.tokens["access_token"], body=rpc("tools/list")))
        self.assertEqual(response.status_code, 401)

    def test_a_revoked_token_is_401(self):
        oauth_service.revoke(self.tokens["access_token"])
        response = run(_post("/mcp", token=self.tokens["access_token"], body=rpc("tools/list")))
        self.assertEqual(response.status_code, 401)

    def test_a_user_who_lost_the_permission_is_401(self):
        self.staff.user_permissions.clear()
        response = run(_post("/mcp", token=self.tokens["access_token"], body=rpc("tools/list")))
        self.assertEqual(response.status_code, 401)

    def test_off_means_404_everywhere(self):
        with override_settings(ADMIN_MCP_ENABLED=False):
            mcp = run(_post("/mcp", token=self.tokens["access_token"], body=INITIALIZE))
            register = run(_post("/oauth/register", body={"redirect_uris": ["https://claude.ai/cb"]}))
            token = run(_post("/oauth/token", body={}))
            well_known = run(_get("/.well-known/oauth-authorization-server"))
            resource = run(_get("/.well-known/oauth-protected-resource/mcp"))
        self.assertEqual(
            [mcp.status_code, register.status_code, token.status_code, well_known.status_code, resource.status_code],
            [404, 404, 404, 404, 404],
        )


class McpProtocolTests(ToolCallTestCase):

    def setUp(self):
        super().setUp()
        self.staff = make_user("ops", allowed=True)
        self.token = issue_tokens(self.staff)["access_token"]

    def test_initialize(self):
        response = run(_post("/mcp", token=self.token, body=INITIALIZE))
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertEqual(result["serverInfo"]["name"], "Goatza (local)")
        self.assertIn("LOCAL", result["instructions"])

    def test_tools_list_has_every_tool_with_annotations(self):
        response = run(_post("/mcp", token=self.token, body=rpc("tools/list"),
                             headers={"MCP-Protocol-Version": "2025-06-18"}))
        tools = response.json()["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, [
            "guide", "list_models", "describe_model", "run_query", "run_script",
            "list_runs", "get_run", "list_inbox", "view_inbox", "find_place",
            "place_location", "post_trials", "import_training_library", "list_reports",
            "run_report", "save_report", "daily_summary", "export_csv",
        ])
        for tool in tools:
            annotations = tool["annotations"]
            if tool["name"] in WRITE_TOOLS:
                self.assertFalse(annotations["readOnlyHint"], tool["name"])
                self.assertTrue(annotations["destructiveHint"], tool["name"])
                self.assertTrue(tool["description"].startswith("Preview first."), tool["name"])
            else:
                self.assertTrue(annotations["readOnlyHint"], tool["name"])
                # Only the place tools reach outside Goatza (Google).
                self.assertEqual(
                    annotations["openWorldHint"], tool["name"] in ("find_place", "place_location"), tool["name"]
                )
            self.assertTrue(tool["title"])

    def test_every_answer_starts_with_the_environment(self):
        response = run(_post("/mcp", token=self.token, body=rpc(
            "tools/call", {"name": "run_query", "arguments": {"sql": "select 1 as one"}}
        ), headers={"MCP-Protocol-Version": "2025-06-18"}))
        result, text = tool_text(response)
        self.assertFalse(result["isError"])
        self.assertTrue(text.startswith("[LOCAL]\n"), text[:40])
        self.assertIn('"columns": ["one"]', text)

    def test_an_error_answer_is_flagged_and_still_audited(self):
        response = run(_post("/mcp", token=self.token, body=rpc(
            "tools/call", {"name": "run_query", "arguments": {"sql": "delete from accounts_user"}}
        ), headers={"MCP-Protocol-Version": "2025-06-18"}))
        result, text = tool_text(response)
        self.assertTrue(result["isError"])
        self.assertTrue(text.startswith("[LOCAL]\n"))
        run_row = Run.objects.get()
        self.assertEqual((run_row.tool, run_row.status, run_row.user_id), ("run_query", "error", self.staff.pk))

    def test_two_people_at_once_each_see_themselves(self):
        other = make_user("ops2", allowed=True)
        other_token = issue_tokens(other)["access_token"]

        async def both():
            calls = [
                _post("/mcp", token=token, body=rpc("tools/call", {"name": "guide", "arguments": {}}),
                      headers={"MCP-Protocol-Version": "2025-06-18"})
                for token in (self.token, other_token, self.token, other_token)
            ]
            return await asyncio.gather(*calls)

        answers = run(both())
        texts = [tool_text(answer)[1] for answer in answers]

        def who(text):
            return text.split("Signed in as: ", 1)[1].split("\n", 1)[0]

        self.assertEqual([who(t) for t in texts], ["ops", "ops2", "ops", "ops2"])
        self.assertEqual(
            sorted(Run.objects.values_list("user__username", flat=True)),
            ["ops", "ops", "ops2", "ops2"],
        )
