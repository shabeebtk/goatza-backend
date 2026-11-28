"""Throttle for scouting writes. The rate lives in DEFAULT_THROTTLE_RATES."""

from rest_framework.permissions import SAFE_METHODS
from rest_framework.throttling import UserRateThrottle


class ScoutingWriteThrottle(UserRateThrottle):
    """
    120/hour per USER (``scouting_writes``) on every POST / PATCH under
    /scouting/. Per user, not per actor: only a person acting as themselves
    may use scouting at all, so an org header buys nothing here.

    Reads are never counted: the views that answer a GET and the ones that
    write are different classes today, and this keeps it that way if one
    ever answers both.
    """

    scope = "scouting_writes"

    def allow_request(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return super().allow_request(request, view)
