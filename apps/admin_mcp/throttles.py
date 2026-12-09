"""
Throttles for the connector's OAuth endpoints: per IP, for every caller (the
``app_events`` shape). They are plain Django views, so the views call
``allow(request, throttle_class)`` themselves rather than through DRF.

Light on purpose. A connector registers once and refreshes about hourly, but
every claude.ai user reaches us from the same few addresses, so a tight
per-IP limit would lock out everyone at once. Like every throttle here they
fail OPEN when Redis is down (core/throttles.py).
"""

from rest_framework.throttling import AnonRateThrottle


class _PerIpThrottle(AnonRateThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class RegisterThrottle(_PerIpThrottle):
    scope = "admin_mcp_register"


class TokenThrottle(_PerIpThrottle):
    scope = "admin_mcp_token"


def allow(request, throttle_class) -> bool:
    return throttle_class().allow_request(request, None)
