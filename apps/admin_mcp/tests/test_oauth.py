"""
The connector's OAuth 2.1: discovery, registration, authorize + consent, the
code, the token endpoint, refresh, revoke, and that nothing secret is logged.
"""

import logging
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.admin_mcp.models import OAuthAuthCode, OAuthToken
from apps.admin_mcp.services import oauth_service
from apps.admin_mcp.tests.base import (
    PUBLIC_URL,
    REDIRECT_URI,
    AdminMcpTestCase,
    make_client,
    make_user,
    pkce_pair,
)
from core.log_redaction import redact_token_paths

FORM = "application/x-www-form-urlencoded"


class MetadataTests(AdminMcpTestCase):

    def test_protected_resource_metadata_at_both_paths(self):
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            body = self.client.get(path).json()
            self.assertEqual(body["resource"], PUBLIC_URL)
            self.assertEqual(body["authorization_servers"], ["http://localhost"])
            self.assertEqual(body["scopes_supported"], ["admin"])

    def test_authorization_server_metadata_is_built_from_the_public_url(self):
        body = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(body["issuer"], "http://localhost")
        self.assertEqual(body["authorization_endpoint"], "http://localhost/oauth/authorize")
        self.assertEqual(body["token_endpoint"], "http://localhost/oauth/token")
        self.assertEqual(body["registration_endpoint"], "http://localhost/oauth/register")
        self.assertEqual(body["revocation_endpoint"], "http://localhost/oauth/revoke")
        self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(body["token_endpoint_auth_methods_supported"], ["none"])

    @override_settings(ADMIN_MCP_ENABLED=False)
    def test_off_means_404(self):
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-authorization-server",
            "/oauth/authorize",
        ):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.post("/oauth/register", {}, content_type="application/json").status_code, 404)
        self.assertEqual(self.client.post("/oauth/token", {}).status_code, 404)


class RegisterTests(AdminMcpTestCase):

    def _register(self, uris, **extra):
        return self.client.post(
            "/oauth/register", {"client_name": "Claude", "redirect_uris": uris, **extra},
            content_type="application/json",
        )

    def test_the_allowed_hosts_register(self):
        for uri in (
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
            "https://chatgpt.com/connector_platform_oauth_redirect",
        ):
            response = self._register([uri])
            self.assertEqual(response.status_code, 201, response.content)
            body = response.json()
            self.assertTrue(body["client_id"])
            self.assertEqual(body["redirect_uris"], [uri])
            self.assertEqual(response["Cache-Control"], "no-store")

    def test_loopback_on_any_port(self):
        for uri in ("http://localhost:53682/callback", "http://127.0.0.1:9999/cb", "http://localhost/cb"):
            self.assertEqual(self._register([uri]).status_code, 201, uri)

    def test_a_refused_uri_is_named(self):
        response = self._register(["https://evil.example/cb"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_redirect_uri")
        self.assertIn("https://evil.example/cb", response.json()["error_description"])

    def test_plain_http_off_loopback_is_refused(self):
        self.assertEqual(self._register(["http://claude.ai/cb"]).status_code, 400)

    @override_settings(ADMIN_MCP_EXTRA_REDIRECT_HOSTS=["connectors.example"])
    def test_an_extra_host_is_allowed(self):
        self.assertEqual(self._register(["https://connectors.example/cb"]).status_code, 201)


class AuthorizeTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.oauth_client = make_client()
        self.verifier, self.challenge = pkce_pair()
        self.staff = make_user("ops", allowed=True)

    def _url(self, **overrides):
        params = {
            "response_type": "code",
            "client_id": self.oauth_client.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
            "state": "st-123",
            "scope": "admin",
            "resource": PUBLIC_URL,
        }
        params.update(overrides)
        return "/oauth/authorize?" + urlencode(params)

    def test_signed_out_goes_to_the_admin_login(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("admin:login")))
        self.assertIn("next=", response["Location"])

    def test_non_staff_is_403(self):
        self.client.force_login(make_user("player"))
        self.assertEqual(self.client.get(self._url()).status_code, 403)

    def test_staff_without_the_permission_is_403(self):
        self.client.force_login(make_user("helper", staff=True))
        self.assertEqual(self.client.get(self._url()).status_code, 403)

    def test_consent_shows_the_environment(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "LOCAL")
        self.assertContains(response, 'value="allow"')
        self.assertContains(response, "claude.ai")

    @override_settings(ADMIN_MCP_ENV_LABEL="production")
    def test_consent_shows_production_loudly(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self._url()), "env-production")

    def test_deny_redirects_with_access_denied_and_state(self):
        self.client.force_login(self.staff)
        response = self.client.post(self._url(), {"decision": "deny"})
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response["Location"])
        self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", REDIRECT_URI)
        query = parse_qs(location.query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertEqual(query["state"], ["st-123"])
        self.assertFalse(OAuthAuthCode.objects.exists())

    def test_allow_redirects_with_a_code_and_state(self):
        self.client.force_login(self.staff)
        response = self.client.post(self._url(), {"decision": "allow"})
        query = parse_qs(urlsplit(response["Location"]).query)
        self.assertTrue(query["code"][0])
        self.assertEqual(query["state"], ["st-123"])
        row = OAuthAuthCode.objects.get()
        self.assertNotEqual(row.code_hash, query["code"][0])  # only the hash is stored

    def test_an_unknown_client_is_never_redirected(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._url(client_id="nope"))
        self.assertEqual(response.status_code, 400)

    def test_an_unregistered_redirect_uri_is_never_redirected(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._url(redirect_uri="https://claude.ai/other"))
        self.assertEqual(response.status_code, 400)

    def test_pkce_is_required(self):
        response = self.client.get(self._url(code_challenge_method="plain"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["error"], ["invalid_request"])


class TokenTests(AdminMcpTestCase):

    def setUp(self):
        super().setUp()
        self.oauth_client = make_client()
        self.staff = make_user("ops", allowed=True)
        self.verifier, challenge = pkce_pair()
        self.code = oauth_service.create_code(
            client=self.oauth_client, user=self.staff, redirect_uri=REDIRECT_URI,
            code_challenge=challenge, scope="admin", resource=PUBLIC_URL,
        )

    def _exchange(self, **overrides):
        form = {
            "grant_type": "authorization_code",
            "code": self.code,
            "client_id": self.oauth_client.client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": self.verifier,
            "resource": PUBLIC_URL,
        }
        form.update(overrides)
        return self.client.post("/oauth/token", urlencode(form), content_type=FORM)

    def _refresh(self, refresh_token):
        return self.client.post("/oauth/token", urlencode({
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.oauth_client.client_id,
        }), content_type=FORM)

    def test_the_code_works_once(self):
        first = self._exchange()
        self.assertEqual(first.status_code, 200, first.content)
        body = first.json()
        self.assertEqual(body["token_type"], "Bearer")
        self.assertEqual(body["expires_in"], 3600)
        self.assertEqual(first["Cache-Control"], "no-store")
        second = self._exchange()
        self.assertEqual(second.status_code, 400)
        self.assertEqual(second.json()["error"], "invalid_grant")

    def test_an_expired_code_is_refused(self):
        later = timezone.now() + timedelta(minutes=6)
        self.patch("apps.admin_mcp.services.oauth_service.timezone.now", return_value=later)
        response = self._exchange()
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertIn("expired", response.json()["error_description"])

    def test_a_pkce_mismatch_is_refused(self):
        response = self._exchange(code_verifier=pkce_pair()[0])
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_a_redirect_uri_mismatch_is_refused(self):
        response = self._exchange(redirect_uri="https://claude.ai/elsewhere")
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_a_resource_mismatch_is_refused(self):
        response = self._exchange(resource="https://other.example/mcp")
        self.assertEqual(response.json()["error"], "invalid_target")

    def test_a_spent_code_cannot_be_retried_after_a_mistake(self):
        self._exchange(code_verifier="wrong" * 10)
        self.assertEqual(self._exchange().json()["error"], "invalid_grant")

    def test_json_is_refused(self):
        response = self.client.post("/oauth/token", {
            "grant_type": "authorization_code", "code": self.code,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_refresh_rotates(self):
        tokens = self._exchange().json()
        new = self._refresh(tokens["refresh_token"])
        self.assertEqual(new.status_code, 200)
        self.assertNotEqual(new.json()["access_token"], tokens["access_token"])
        self.assertIsNone(oauth_service.verify_access_token(tokens["access_token"]))
        self.assertIsNotNone(oauth_service.verify_access_token(new.json()["access_token"]))
        again = self._refresh(tokens["refresh_token"])
        self.assertEqual(again.json()["error"], "invalid_grant")

    def test_a_revoked_users_refresh_is_invalid_grant(self):
        tokens = self._exchange().json()
        self.staff.user_permissions.clear()
        response = self._refresh(tokens["refresh_token"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertIsNone(oauth_service.verify_access_token(tokens["access_token"]))

    def test_revoke_ends_the_pair(self):
        tokens = self._exchange().json()
        response = self.client.post("/oauth/revoke", urlencode({"token": tokens["refresh_token"]}), content_type=FORM)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(oauth_service.verify_access_token(tokens["access_token"]))
        self.assertIsNotNone(OAuthToken.objects.get().revoked_at)
        # Unknown tokens answer 200 too (RFC 7009).
        unknown = self.client.post("/oauth/revoke", urlencode({"token": "nope"}), content_type=FORM)
        self.assertEqual(unknown.status_code, 200)

    def test_only_hashes_are_stored(self):
        tokens = self._exchange().json()
        row = OAuthToken.objects.get()
        self.assertNotIn(tokens["access_token"], (row.access_hash, row.refresh_hash))
        self.assertEqual(row.access_hash, oauth_service.digest(tokens["access_token"]))


class NoSecretsInLogsTests(AdminMcpTestCase):

    def test_a_whole_sign_in_logs_no_token_code_or_verifier(self):
        staff = make_user("ops", allowed=True)
        verifier, challenge = pkce_pair()
        client = Client()
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("apps.admin_mcp").info("start")
            registered = client.post(
                "/oauth/register", {"client_name": "Claude", "redirect_uris": [REDIRECT_URI]},
                content_type="application/json",
            ).json()
            client.force_login(staff)
            query = urlencode({
                "response_type": "code", "client_id": registered["client_id"],
                "redirect_uri": REDIRECT_URI, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s", "resource": PUBLIC_URL,
            })
            location = client.post("/oauth/authorize?" + query, {"decision": "allow"})["Location"]
            code = parse_qs(urlsplit(location).query)["code"][0]
            tokens = client.post("/oauth/token", urlencode({
                "grant_type": "authorization_code", "code": code,
                "client_id": registered["client_id"], "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier, "resource": PUBLIC_URL,
            }), content_type=FORM).json()
            refreshed = client.post("/oauth/token", urlencode({
                "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                "client_id": registered["client_id"],
            }), content_type=FORM).json()
            # A refused one logs too.
            client.post("/oauth/token", urlencode({
                "grant_type": "authorization_code", "code": code,
                "client_id": registered["client_id"], "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            }), content_type=FORM)
        text = "\n".join(logs.output)
        self.assertIn("token issued", text)
        for secret in (
            code, verifier, challenge, tokens["access_token"], tokens["refresh_token"],
            refreshed["access_token"], refreshed["refresh_token"],
        ):
            self.assertNotIn(secret, text)

    def test_the_redaction_filter_strips_oauth_query_strings(self):
        line = 'GET /oauth/authorize?code_challenge=abc&state=xyz HTTP/1.1" 302'
        self.assertNotIn("abc", redact_token_paths(line))
        self.assertIn("/oauth/authorize?", redact_token_paths(line))
