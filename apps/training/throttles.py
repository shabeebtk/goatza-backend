"""Throttle for training writes. The rate lives in DEFAULT_THROTTLE_RATES."""

from rest_framework.permissions import SAFE_METHODS
from rest_framework.throttling import UserRateThrottle


class TrainingWriteThrottle(UserRateThrottle):
    """
    240/hour per USER (``training_writes``) on every POST / PATCH under
    /training/. Per user, not per actor: only a person acting as themselves
    may train at all, so an org header buys nothing here.

    Reads are never counted (the live screen's prefill, the library, history).
    """

    scope = "training_writes"

    def allow_request(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return super().allow_request(request, view)
