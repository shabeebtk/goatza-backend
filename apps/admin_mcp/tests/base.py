"""
Shared fixtures for the admin connector's tests.

Only time, the network and storage are mocked: storage through MagicMock
fakes patched where each module looks it up (as the repo's other storage
tests do), the network by patching the two network calls of
``engine/media.py``. Everything else — the engine, the guards, the
serializers, the services, the views — runs for real against the test
database.

A tool that runs through ``execute_tool_sync`` (a Run row, ``[ENV]``, the
argument check) closes old connections, as the MCP threads must; that is only
safe outside a TestCase's wrapping transaction, so those tests are
TransactionTestCases (``ToolCallTestCase``). Everything else calls a tool's
handler, the engine or the services directly inside an ordinary TestCase.
"""

import base64
import hashlib
import io
import secrets
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings

from apps.accounts.models import User
from apps.admin_mcp.models import OAuthClient
from apps.admin_mcp.services import oauth_service
from apps.admin_mcp.tools.base import Call, Caller
from apps.legal.testing import accept_current_terms

PUBLIC_URL = "http://localhost/mcp"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
MEDIA = "https://media.goatza.test"

MCP_SETTINGS = {
    "ADMIN_MCP_ENABLED": True,
    "ADMIN_MCP_PUBLIC_URL": PUBLIC_URL,
    "ADMIN_MCP_ENV_LABEL": "local",
    "ADMIN_MCP_EXTRA_REDIRECT_HOSTS": [],
    "ADMIN_MCP_TRIALS_ORGS": ["goatzatrials"],
    "ALLOWED_HOSTS": ["testserver", "localhost"],
    "MEDIA_PUBLIC_BASE_URL": MEDIA,
    "FRONTEND_BASE_URL": "https://goatza.test",
    "PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"],
    "CELERY_ENABLED": False,
}

# A real R2Service against fake credentials: presigning is local, no network.
FAKE_R2 = {
    "FILE_STORAGE_PROVIDER": "r2",
    "R2_ACCOUNT_ID": "testaccount",
    "R2_ACCESS_KEY_ID": "test-access-key",
    "R2_SECRET_ACCESS_KEY": "test-secret-key",
    "R2_BUCKET": "test-bucket",
}


def make_user(username, *, staff=False, allowed=False, superuser=False, **fields):
    user = User.objects.create_user(
        email=fields.pop("email", f"{username}@example.com"),
        password="pass1234",
        username=username,
        is_staff=staff or allowed or superuser,
        is_superuser=superuser,
        **fields,
    )
    if allowed:
        user.user_permissions.add(
            Permission.objects.get(codename="use_admin_mcp", content_type__app_label="admin_mcp")
        )
    accept_current_terms(user)
    # Permissions are cached on the instance: hand back a fresh one.
    return User.objects.get(pk=user.pk)


def pkce_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def make_client(name="Claude", redirect_uri=REDIRECT_URI):
    return oauth_service.register_client({"client_name": name, "redirect_uris": [redirect_uri]})


def issue_tokens(user, client=None):
    """A real token pair for ``user`` through the service's own code path."""
    client = client or make_client()
    verifier, challenge = pkce_pair()
    code = oauth_service.create_code(
        client=client, user=user, redirect_uri=REDIRECT_URI,
        code_challenge=challenge, scope="admin", resource=PUBLIC_URL,
    )
    return oauth_service.exchange_code(
        code=code, client_id=client.client_id, redirect_uri=REDIRECT_URI,
        code_verifier=verifier, resource=PUBLIC_URL,
    )


def call(user, **args):
    return Call(user=user, client_name="tests", args=args)


def caller(user):
    return Caller(user_id=str(user.pk), client_name="tests")


def storage_fake(objects=None):
    """A MagicMock storage whose head_object knows ``objects``
    ({key: {"size_bytes", "content_type"}})."""
    objects = {} if objects is None else objects
    storage = MagicMock()
    storage.head_object.side_effect = lambda key: dict(objects[key]) if key in objects else None
    return storage


def jpeg_bytes(width=64, height=48, color=(200, 30, 30), noise=False):
    from PIL import Image

    if noise:
        import os

        img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        img = Image.new("RGB", (width, height), color)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def inbox_key(batch=None, ext="jpg"):
    return f"admin/inbox/{batch or uuid.uuid4()}/{uuid.uuid4()}.{ext}"


def make_inbox_item(kind="image", *, used=False, **fields):
    from django.utils import timezone

    from apps.admin_mcp.models import InboxItem

    ext = "mp4" if kind == "video" else "jpg"
    key = fields.pop("key", inbox_key(ext=ext))
    folder = key.rsplit("/", 1)[0]
    thumb = fields.pop("thumbnail_key", f"{folder}/{uuid.uuid4()}.webp")
    item = InboxItem.objects.create(
        kind=kind,
        key=key,
        url=f"{MEDIA}/{key}",
        thumbnail_key=thumb,
        thumbnail_url=f"{MEDIA}/{thumb}",
        content_type=fields.pop("content_type", "video/mp4" if kind == "video" else "image/jpeg"),
        size_bytes=fields.pop("size_bytes", 2_000_000 if kind == "video" else 300_000),
        duration=fields.pop("duration", 12 if kind == "video" else None),
        width=fields.pop("width", 1280),
        height=fields.pop("height", 720),
        **fields,
    )
    if used:
        item.used_at = timezone.now()
        item.used_for_type = "recruitment"
        item.used_for_id = str(uuid.uuid4())
        item.used_for_label = "Old trial"
        item.save()
    return item


@override_settings(**MCP_SETTINGS)
class AdminMcpTestCase(TestCase):

    def setUp(self):
        cache.clear()

    def patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked


def end_other_sessions():
    """Close every other session on the test database: the MCP threads'
    connections outlive a test, and a later flush or the final DROP DATABASE
    must not wait on them."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )


@override_settings(**MCP_SETTINGS)
class ToolCallTestCase(TransactionTestCase):
    """Calls through execute_tool_sync, as the MCP threads do."""

    def setUp(self):
        cache.clear()
        self.addCleanup(end_other_sessions)

    def patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def run_tool(self, user, name, **args):
        from apps.admin_mcp.tools.base import execute_tool_sync

        return execute_tool_sync(name, args, caller(user))


def org_with_owner(handle="goatzatrials", owner=None):
    from apps.organization.models import Organization, OrganizationMember

    org = Organization.objects.create(name=handle.title(), username=handle, type=Organization.Type.CLUB)
    owner = owner or make_user(f"{handle}_owner")
    member = OrganizationMember.objects.create(
        organization=org, user=owner, role=OrganizationMember.Role.OWNER
    )
    return org, member


def fake_request(actor):
    return SimpleNamespace(actor=actor, user=None)
