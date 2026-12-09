"""
The connector's OAuth 2.1 endpoints: plain Django views (no DRF, no JWT).

What Claude's connector needs, all here: a 401 on /mcp starts sign-in;
discovery through the protected-resource metadata; Dynamic Client
Registration; PKCE S256; form-encoded token requests; refresh tokens that
rotate; invalid_grant for a dead refresh token; and every endpoint answering
well under 10 seconds (each is a few indexed queries).

Off (ADMIN_MCP_ENABLED unset) every view here is a 404, exactly as if the
route did not exist. Server-to-server endpoints are csrf_exempt; the consent
form is a normal CSRF-protected Django form on the admin session.

Never logged: a token, a code, a verifier, a query string.
"""

import json
import logging
from functools import wraps
from urllib.parse import urlencode, urlsplit

from django.contrib.auth.views import redirect_to_login
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.admin_mcp import conf
from apps.admin_mcp.models import OAuthClient
from apps.admin_mcp.permissions import can_use_admin_mcp
from apps.admin_mcp.services import oauth_service
from apps.admin_mcp.services.oauth_service import OAuthError
from apps.admin_mcp.throttles import RegisterThrottle, TokenThrottle, allow

logger = logging.getLogger(__name__)

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


def require_enabled(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not conf.enabled():
            raise Http404()
        return view(request, *args, **kwargs)

    return wrapper


def _no_store(response):
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    return response


def _oauth_error(error: OAuthError):
    return _no_store(JsonResponse(error.as_dict(), status=error.status))


def _throttled():
    response = JsonResponse(
        {
            "error": "temporarily_unavailable",
            "error_description": "Too many requests. Try again in a minute.",
        },
        status=429,
    )
    response["Retry-After"] = "60"
    return _no_store(response)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@require_enabled
@require_GET
def protected_resource_metadata(request):
    """RFC 9728, at /.well-known/oauth-protected-resource and …/mcp."""
    return JsonResponse({
        "resource": conf.public_url(),
        "authorization_servers": [conf.issuer()],
        "scopes_supported": [conf.SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": f"Goatza ({conf.env_label()})",
    })


@require_enabled
@require_GET
def authorization_server_metadata(request):
    """RFC 8414. Every URL from ADMIN_MCP_PUBLIC_URL's origin, never the request."""
    issuer = conf.issuer()
    return JsonResponse({
        "issuer": issuer,
        "authorization_endpoint": issuer + "/oauth/authorize",
        "token_endpoint": issuer + "/oauth/token",
        "registration_endpoint": issuer + "/oauth/register",
        "revocation_endpoint": issuer + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [conf.SCOPE],
    })


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@csrf_exempt
@require_enabled
@require_POST
def register(request):
    if not allow(request, RegisterThrottle):
        return _throttled()
    try:
        body = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return _oauth_error(OAuthError("invalid_client_metadata", "The body must be JSON."))
    try:
        client = oauth_service.register_client(body)
    except OAuthError as e:
        logger.info("admin_mcp | register refused | error=%s", e.error)
        return _oauth_error(e)
    return _no_store(JsonResponse(oauth_service.client_payload(client), status=201))


# ---------------------------------------------------------------------------
# Authorize + consent
# ---------------------------------------------------------------------------


class _Unredirectable(Exception):
    """An authorize error that must NOT go back to the redirect URI: the
    client or the URI itself is unknown (RFC 6749 §4.1.2.1)."""


class _Redirectable(Exception):
    def __init__(self, error, description=""):
        super().__init__(description or error)
        self.error = error
        self.description = description


def _redirect_with(redirect_uri, params):
    separator = "&" if urlsplit(redirect_uri).query else "?"
    return HttpResponseRedirect(redirect_uri + separator + urlencode(params))


def _validated_authorize_params(query):
    """(client, params) for a valid authorize request; raises _Unredirectable
    or _Redirectable otherwise. Checks the client and the exact redirect URI
    first, because nothing may be redirected before both are known."""
    client_id = query.get("client_id", "")
    redirect_uri = query.get("redirect_uri", "")
    client = OAuthClient.objects.filter(client_id=client_id).first() if client_id else None
    if client is None:
        raise _Unredirectable("Unknown client. Remove the connector and add it again.")
    if not redirect_uri or not oauth_service.redirect_uri_matches(client.redirect_uris, redirect_uri):
        raise _Unredirectable("This redirect URI is not registered for the client.")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": query.get("state", ""),
        "scope": query.get("scope", "") or conf.SCOPE,
        "resource": query.get("resource", ""),
        "code_challenge": query.get("code_challenge", ""),
        "code_challenge_method": query.get("code_challenge_method", ""),
    }
    if query.get("response_type") != "code":
        raise _Redirectable("unsupported_response_type", "response_type must be code.")
    if not params["code_challenge"] or params["code_challenge_method"] != "S256":
        raise _Redirectable("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    if not 43 <= len(params["code_challenge"]) <= 128:
        raise _Redirectable("invalid_request", "code_challenge is malformed.")
    if conf.SCOPE not in params["scope"].split():
        raise _Redirectable("invalid_scope", f'The only scope is "{conf.SCOPE}".')
    if params["resource"] and not conf.same_resource(params["resource"]):
        raise _Redirectable("invalid_target", "Unknown resource.")
    return client, params


def _plain_page(request, *, status, title, message):
    return render(
        request,
        "admin_mcp/message.html",
        {"title": title, "message": message, "env": conf.env_upper()},
        status=status,
    )


@require_enabled
@require_http_methods(["GET", "POST"])
def authorize(request):
    try:
        client, params = _validated_authorize_params(request.GET)
    except _Unredirectable as e:
        return _plain_page(request, status=400, title="Can't connect", message=str(e))
    except _Redirectable as e:
        redirect_uri = request.GET.get("redirect_uri", "")
        out = {"error": e.error, "error_description": e.description}
        if request.GET.get("state"):
            out["state"] = request.GET["state"]
        return _redirect_with(redirect_uri, out)

    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path(), login_url=reverse("admin:login"))

    if not can_use_admin_mcp(request.user):
        return _plain_page(
            request, status=403, title="Not allowed",
            message="This account can't use the admin connector.",
        )

    if request.method == "POST":
        state = {"state": params["state"]} if params["state"] else {}
        if request.POST.get("decision") != "allow":
            logger.info("admin_mcp | consent denied | user=%s | client=%s", request.user.pk, client.client_name)
            return _redirect_with(params["redirect_uri"], {"error": "access_denied", **state})
        code = oauth_service.create_code(
            client=client,
            user=request.user,
            redirect_uri=params["redirect_uri"],
            code_challenge=params["code_challenge"],
            scope=conf.SCOPE,
            resource=params["resource"],
        )
        logger.info("admin_mcp | consent given | user=%s | client=%s", request.user.pk, client.client_name)
        return _redirect_with(params["redirect_uri"], {"code": code, **state})

    user = request.user
    return render(request, "admin_mcp/consent.html", {
        "env": conf.env_upper(),
        "env_key": conf.env_label(),
        "client_name": client.client_name or "An MCP client",
        "username": user.username or user.email or str(user.pk),
        "redirect_host": urlsplit(params["redirect_uri"]).netloc,
        "action": request.get_full_path(),
    })


# ---------------------------------------------------------------------------
# Token, revoke
# ---------------------------------------------------------------------------


def _is_form(request) -> bool:
    return (request.content_type or "").lower() == FORM_CONTENT_TYPE


@csrf_exempt
@require_enabled
@require_POST
def token(request):
    if not allow(request, TokenThrottle):
        return _throttled()
    if not _is_form(request):
        return _oauth_error(OAuthError("invalid_request", f"Send the request as {FORM_CONTENT_TYPE}."))

    data = request.POST
    grant_type = data.get("grant_type", "")
    try:
        if grant_type == "authorization_code":
            body = oauth_service.exchange_code(
                code=data.get("code", ""),
                client_id=data.get("client_id", ""),
                redirect_uri=data.get("redirect_uri", ""),
                code_verifier=data.get("code_verifier", ""),
                resource=data.get("resource", ""),
            )
        elif grant_type == "refresh_token":
            body = oauth_service.refresh(
                refresh_token=data.get("refresh_token", ""),
                client_id=data.get("client_id", ""),
            )
        else:
            raise OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token.")
    except OAuthError as e:
        logger.info("admin_mcp | token refused | grant=%s | error=%s", grant_type or "-", e.error)
        return _oauth_error(e)
    return _no_store(JsonResponse(body))


@csrf_exempt
@require_enabled
@require_POST
def revoke(request):
    """RFC 7009: revokes the token's pair and always answers 200."""
    if not allow(request, TokenThrottle):
        return _throttled()
    raw = request.POST.get("token", "") if _is_form(request) else ""
    oauth_service.revoke(raw)
    return _no_store(JsonResponse({}))
