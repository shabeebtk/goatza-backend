"""Throttle for badge writes. The rate lives in DEFAULT_THROTTLE_RATES."""

from rest_framework.permissions import SAFE_METHODS
from rest_framework.throttling import UserRateThrottle


class BadgeWriteThrottle(UserRateThrottle):
    """
    120/hour per USER (``badges_writes``) on every POST / PATCH under
    /badges/ (marking seen, the profile switch). Per user: only a person
    acting as themselves has badges. Reads are never counted.
    """

    scope = "badges_writes"

    def allow_request(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return super().allow_request(request, view)
