import jwt as pyjwt
from django.conf import settings

# Keep equal to SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"] (30 days).
REFRESH_COOKIE_MAX_AGE = 60 * 60 * 24 * 30


def _cookie_domain():
    # None (host-only) is correct for the Vercel `/api` proxy topology.
    # Set AUTH_COOKIE_DOMAIN (e.g. ".goatza.com") only if the app later
    # moves to an api.goatza.com subdomain AND the cookie must be visible
    # to Next.js middleware.
    return getattr(settings, "AUTH_COOKIE_DOMAIN", None)


def set_refresh_key_cookie(response, refresh_token):
    response.set_cookie(
        key="refresh_token",
        value=str(refresh_token),
        max_age=REFRESH_COOKIE_MAX_AGE,  # persistent — survives browser restarts
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        domain=_cookie_domain(),
    )


def unverified_refresh_jti(raw):
    """
    The jti inside a refresh token, WITHOUT checking its signature, or None.

    Good only for naming something that belongs to the token: its grace entry
    (TokenRefreshAPIView) and its rate-limit bucket (TokenRefreshThrottle).
    Anyone can write any jti, so never trust it, or any other claim read this
    way, to say who is asking.
    """
    if not raw:
        return None
    try:
        jti = pyjwt.decode(raw, options={"verify_signature": False}).get("jti")
    except Exception:
        return None
    return jti if isinstance(jti, str) and jti else None


def delete_refresh_key_cookie(response):
    # Attributes must mirror set_refresh_key_cookie or deletion silently fails.
    response.delete_cookie(
        key="refresh_token",
        path="/",
        samesite="Lax",
        domain=_cookie_domain(),
    )
