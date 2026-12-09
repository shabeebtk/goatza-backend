"""
The connector's settings, read at CALL time (so ``override_settings`` in tests
and a changed environment both apply), and every URL derived from
``ADMIN_MCP_PUBLIC_URL`` — never from a request.
"""

from urllib.parse import urlsplit

from django.conf import settings

SCOPE = "admin"

# https redirect hosts every install accepts. ADMIN_MCP_EXTRA_REDIRECT_HOSTS
# adds to these; loopback http is handled separately (Claude Code).
BASE_REDIRECT_HOSTS = ("claude.ai", "claude.com", "chatgpt.com", "chat.openai.com")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1")


def enabled() -> bool:
    return bool(getattr(settings, "ADMIN_MCP_ENABLED", False))


def public_url() -> str:
    return (getattr(settings, "ADMIN_MCP_PUBLIC_URL", "") or "").rstrip("/")


def issuer() -> str:
    """The origin of ADMIN_MCP_PUBLIC_URL: scheme + host (+ port)."""
    parts = urlsplit(public_url())
    return f"{parts.scheme}://{parts.netloc}"


def public_host() -> str:
    """The Host header /mcp answers to (netloc, port included when set)."""
    return urlsplit(public_url()).netloc


def resource_metadata_url() -> str:
    return issuer() + "/.well-known/oauth-protected-resource/mcp"


def env_label() -> str:
    return (getattr(settings, "ADMIN_MCP_ENV_LABEL", "local") or "local").lower()


def env_upper() -> str:
    return env_label().upper()


def redirect_hosts() -> tuple:
    extra = tuple(getattr(settings, "ADMIN_MCP_EXTRA_REDIRECT_HOSTS", []) or [])
    return BASE_REDIRECT_HOSTS + extra


def script_timeout() -> int:
    return int(getattr(settings, "ADMIN_MCP_SCRIPT_TIMEOUT", 45))


def statement_timeout() -> int:
    return int(getattr(settings, "ADMIN_MCP_STATEMENT_TIMEOUT", 30))


def same_resource(value: str) -> bool:
    """True when a client's `resource` names this server (trailing slash aside)."""
    return (value or "").strip().rstrip("/") == public_url()
