"""
OAuth 2.1 for the admin connector: client registration, codes, tokens.

Everything secret (codes, access and refresh tokens) is
``secrets.token_urlsafe(32)``, handed out once, and stored only as its SHA-256.
Nothing in this module logs a token, a code, a verifier or a query string; a
log line names a row id and a client name at most.
"""

import base64
import hashlib
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.admin_mcp import conf
from apps.admin_mcp.models import OAuthAuthCode, OAuthClient, OAuthToken
from apps.admin_mcp.permissions import can_use_admin_mcp

logger = logging.getLogger(__name__)

CODE_TTL = timedelta(minutes=5)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
LAST_USED_EVERY = timedelta(minutes=1)

# How long a token row is kept after its refresh token expired (the cleanup).
TOKEN_KEEP_AFTER_EXPIRY = timedelta(days=7)

MAX_REDIRECT_URIS = 10
MAX_CLIENT_NAME = 200


class OAuthError(Exception):
    """An RFC 6749 / 7591 error: `error` is the code, `description` the
    sentence, `status` the HTTP status."""

    def __init__(self, error, description="", status=400):
        super().__init__(description or error)
        self.error = error
        self.description = description
        self.status = status

    def as_dict(self):
        body = {"error": self.error}
        if self.description:
            body["error_description"] = self.description
        return body


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


# ---------------------------------------------------------------------------
# Redirect URIs
# ---------------------------------------------------------------------------


def _is_loopback(parts) -> bool:
    return parts.scheme == "http" and parts.hostname in conf.LOOPBACK_HOSTS


def redirect_uri_allowed(uri: str) -> bool:
    """https on an allowed host, or loopback http on any port."""
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 — raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.fragment or parts.username or parts.password or not parts.hostname:
        return False
    if _is_loopback(parts):
        return True
    return parts.scheme == "https" and parts.hostname.lower() in conf.redirect_hosts()


def redirect_uri_matches(registered: list, uri: str) -> bool:
    """Exact match, except a loopback URI matches on any port (RFC 8252 §7.3:
    a native client picks a free port at run time)."""
    if uri in registered:
        return True
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if not _is_loopback(parts):
        return False
    for candidate in registered:
        try:
            other = urlsplit(candidate)
        except ValueError:
            continue
        if (
            _is_loopback(other)
            and other.hostname == parts.hostname
            and other.path == parts.path
            and other.query == parts.query
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Registration (RFC 7591)
# ---------------------------------------------------------------------------


def register_client(body) -> OAuthClient:
    if not isinstance(body, dict):
        raise OAuthError("invalid_client_metadata", "The body must be a JSON object.")

    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty list of URIs.")
    if len(uris) > MAX_REDIRECT_URIS:
        raise OAuthError("invalid_redirect_uri", f"At most {MAX_REDIRECT_URIS} redirect URIs.")
    for uri in uris:
        if not redirect_uri_allowed(uri):
            # Named, so the person can add its host to
            # ADMIN_MCP_EXTRA_REDIRECT_HOSTS. A redirect URI is not a secret.
            raise OAuthError(
                "invalid_redirect_uri",
                f"Redirect URI not allowed: {uri}. Allowed: https on "
                f"{', '.join(conf.redirect_hosts())}, or http://localhost / "
                f"http://127.0.0.1 on any port. Add another host to "
                f"ADMIN_MCP_EXTRA_REDIRECT_HOSTS.",
            )

    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grant_types, list) or "authorization_code" not in grant_types:
        raise OAuthError("invalid_client_metadata", "grant_types must include authorization_code.")
    response_types = body.get("response_types") or ["code"]
    if response_types != ["code"] and "code" not in (response_types or []):
        raise OAuthError("invalid_client_metadata", 'response_types must be ["code"].')

    name = body.get("client_name")
    name = name.strip()[:MAX_CLIENT_NAME] if isinstance(name, str) else ""

    client = OAuthClient(
        client_id=secrets.token_urlsafe(24),
        client_name=name or "MCP client",
        redirect_uris=list(dict.fromkeys(uris)),
    )
    client.save()
    logger.info("admin_mcp | client registered | id=%s | name=%s", client.id, client.client_name)
    return client


def client_payload(client: OAuthClient) -> dict:
    return {
        "client_id": client.client_id,
        "client_name": client.client_name,
        "redirect_uris": client.redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_id_issued_at": int(client.created_at.timestamp()),
    }


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------


def create_code(*, client, user, redirect_uri, code_challenge, scope, resource) -> str:
    raw = new_secret()
    OAuthAuthCode(
        code_hash=digest(raw),
        client=client,
        user=user,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        scope=scope or conf.SCOPE,
        resource=resource or "",
        expires_at=timezone.now() + CODE_TTL,
    ).save()
    return raw


def pkce_s256(verifier: str) -> str:
    raw = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _invalid_grant(description):
    return OAuthError("invalid_grant", description)


def exchange_code(*, code, client_id, redirect_uri, code_verifier, resource=None) -> dict:
    """grant_type=authorization_code → a new token pair.

    The code is CLAIMED first (a conditional UPDATE from unused), so it is
    spent whatever happens next: a second use, or a guess at the verifier,
    finds it gone.
    """
    if not code or not client_id or not redirect_uri or not code_verifier:
        raise OAuthError("invalid_request", "code, client_id, redirect_uri and code_verifier are required.")

    now = timezone.now()
    with transaction.atomic():
        claimed = OAuthAuthCode.objects.filter(
            code_hash=digest(code), used_at__isnull=True,
        ).update(used_at=now)
        if not claimed:
            raise _invalid_grant("The code is invalid or was already used.")
        row = OAuthAuthCode.objects.select_related("client", "user").get(code_hash=digest(code))

    if row.expires_at <= now:
        raise _invalid_grant("The code has expired.")
    if row.client.client_id != client_id:
        raise _invalid_grant("The code was issued to another client.")
    if row.redirect_uri != redirect_uri:
        raise _invalid_grant("redirect_uri does not match the one used to authorize.")
    if not secrets.compare_digest(pkce_s256(code_verifier), row.code_challenge):
        raise _invalid_grant("PKCE verification failed.")
    if resource and not conf.same_resource(resource):
        raise OAuthError("invalid_target", "Unknown resource.")
    if not can_use_admin_mcp(row.user):
        raise _invalid_grant("This account can't use the admin connector.")

    return _issue(row.client, row.user, row.scope or conf.SCOPE)


def _issue(client, user, scope) -> dict:
    access, refresh = new_secret(), new_secret()
    now = timezone.now()
    token = OAuthToken(
        access_hash=digest(access),
        refresh_hash=digest(refresh),
        client=client,
        user=user,
        scope=scope,
        access_expires_at=now + ACCESS_TTL,
        refresh_expires_at=now + REFRESH_TTL,
    )
    token.save()
    OAuthClient.objects.filter(pk=client.pk).update(last_used_at=now)
    logger.info(
        "admin_mcp | token issued | token=%s | user=%s | client=%s",
        token.id, user.pk, client.client_name,
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh,
        "scope": scope or conf.SCOPE,
    }


# ---------------------------------------------------------------------------
# Refresh, revoke
# ---------------------------------------------------------------------------


def refresh(*, refresh_token, client_id) -> dict:
    """grant_type=refresh_token → the old pair revoked, a new pair issued."""
    if not refresh_token or not client_id:
        raise OAuthError("invalid_request", "refresh_token and client_id are required.")

    now = timezone.now()
    with transaction.atomic():
        row = (
            OAuthToken.objects.select_for_update()
            .select_related("client", "user")
            .filter(refresh_hash=digest(refresh_token))
            .first()
        )
        if row is None or row.revoked_at is not None:
            raise _invalid_grant("The refresh token is invalid or was revoked.")
        if row.refresh_expires_at <= now:
            raise _invalid_grant("The refresh token has expired.")
        if row.client.client_id != client_id:
            raise _invalid_grant("The refresh token was issued to another client.")
        if not can_use_admin_mcp(row.user):
            OAuthToken.objects.filter(pk=row.pk).update(revoked_at=now)
            raise _invalid_grant("This account can't use the admin connector.")
        OAuthToken.objects.filter(pk=row.pk).update(revoked_at=now)
        return _issue(row.client, row.user, row.scope or conf.SCOPE)


def revoke(token: str) -> bool:
    """RFC 7009: revoke the pair that `token` (access or refresh) belongs to.
    True when something was revoked; the endpoint answers 200 either way."""
    if not token:
        return False
    hashed = digest(token)
    updated = OAuthToken.objects.filter(
        Q(access_hash=hashed) | Q(refresh_hash=hashed),
        revoked_at__isnull=True,
    ).update(revoked_at=timezone.now())
    return bool(updated)


# ---------------------------------------------------------------------------
# The bearer check on /mcp
# ---------------------------------------------------------------------------


def verify_access_token(token: str):
    """The live OAuthToken for an access token, or None: not revoked, not
    expired, and its user still allowed. Bumps last_used_at at most once a
    minute (a conditional UPDATE, so a burst of calls writes once)."""
    if not token:
        return None
    now = timezone.now()
    row = (
        OAuthToken.objects.select_related("client", "user")
        .filter(access_hash=digest(token), revoked_at__isnull=True, access_expires_at__gt=now)
        .first()
    )
    if row is None or not can_use_admin_mcp(row.user):
        return None
    OAuthToken.objects.filter(pk=row.pk).filter(
        Q(last_used_at__isnull=True) | Q(last_used_at__lt=now - LAST_USED_EVERY)
    ).update(last_used_at=now)
    return row


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def cleanup(now=None) -> dict:
    """Delete expired codes, and tokens whose refresh expired more than 7 days
    ago. Idempotent: a second run finds nothing past either cut-off."""
    now = now or timezone.now()
    codes = OAuthAuthCode.objects.filter(expires_at__lt=now).delete()[0]
    tokens = OAuthToken.objects.filter(
        refresh_expires_at__lt=now - TOKEN_KEEP_AFTER_EXPIRY
    ).delete()[0]
    return {"codes": codes, "tokens": tokens}
