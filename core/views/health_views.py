"""
The infrastructure liveness probe. NOT part of the public data surface.

A PLAIN DJANGO VIEW on purpose — deliberately not a DRF ``APIView``, and the
one endpoint in this app that is neither. Everything DRF wraps a view in is
wrong for a probe Render polls every few seconds, forever:

  * JWTAuthentication — the probe has no token and never will.
  * ``HasAcceptedCurrentTerms`` (the default permission pair, see
    REST_FRAMEWORK in core.settings) — a health check has not accepted terms.
  * AnonRateThrottle ('anon' in core.settings) — a probe is steady traffic from
    ONE address, and every other anonymous caller behind the same proxy hop would
    be sharing that bucket with it. A throttled health check reads as a dead
    service and gets the instance recycled.

It also stays out of ``core.public_urls`` (routed from ``core.urls`` instead):
that file is an allow-list of anonymous reads of OUR data, and this returns a
handful of one-word verdicts about our own plumbing. See the note at the top of
it.

RENDER: the Health Check Path must be set to ``/healthz`` in the service's
dashboard (Settings → Health Check Path). There is no way to declare that from
code, and until it is set Render falls back to "the port is open", which a
process with a dead database still satisfies.

WHAT IT DOES NOT DO: no exception text, no hostnames, no connection strings in
the body — this URL is open to the internet. Failures are named by COMPONENT
and the detail goes to the log (and therefore to Sentry, at ERROR).

ONLY THE DATABASE DECIDES THE HTTP STATUS. Render recycles a container that
answers non-200 here, and since the cache became resilient
(core/cache/resilient.py) a dead Redis no longer stops the app serving — it
makes it slower. Recycling the web service over it would turn a degradation
into an outage, and the replacement container would come up just as unable to
reach Redis. So a degraded cache is reported as a named component at 200, and
only an unreachable Postgres is a 503.
"""

import logging
import threading
import time

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from utils.background_jobs import worker_state
from utils.cache import cache_is_degraded

logger = logging.getLogger(__name__)

# Written and read back inside one request. Short TTL because nothing ever
# reads it again — if the probe dies between the set and the get, the key
# expiring on its own is the only cleanup there is.
_PROBE_KEY = "healthz:probe"
_PROBE_TTL = 10

OK = "ok"
ERROR = "error"
# Reachable but not in use: the breaker is open, so reads miss and writes drop.
# A warning, never a reason to recycle the container.
DEGRADED = "degraded"
# The channel layer has no Redis to talk to at all (REDIS_URL unset in
# production): chat and live notifications cannot work. See CHANNEL_LAYERS.
MISSING = "missing"

# How long one channel-layer verdict is reused. Render polls every few
# seconds; a Redis PING per poll would be thousands of commands a day against
# an Upstash allowance that chat itself needs. In process memory, not the
# cache, for the cache's own reason: Redis may be the thing that is down.
_CHANNELS_TTL_SECONDS = 30
_CHANNELS_PING_TIMEOUT = 1
_channels_lock = threading.Lock()
_channels_verdict = None  # (time.monotonic() reading, verdict)


def _redis_address(layer_config):
    """The first host's URL from a channels_redis CONFIG, or None."""
    hosts = (layer_config.get("CONFIG") or {}).get("hosts") or []
    if not hosts:
        return None
    host = hosts[0]
    if isinstance(host, dict):
        return host.get("address") or None
    return host or None


def _probe_channels():
    layer = settings.CHANNEL_LAYERS.get("default") or {}
    backend = layer.get("BACKEND", "")

    if "redis" not in backend.lower():
        # The in-memory layer (DEBUG without REDIS_URL) has nothing to be down.
        return OK if backend else MISSING

    address = _redis_address(layer)
    if not address:
        return MISSING

    try:
        # A plain synchronous client, built and dropped here: the layer's own
        # pool is asyncio and lives on the consumers' event loop. Connect AND
        # read are bounded, so a blackholed Redis costs this probe one second.
        import redis

        client = redis.Redis.from_url(
            address,
            socket_connect_timeout=_CHANNELS_PING_TIMEOUT,
            socket_timeout=_CHANNELS_PING_TIMEOUT,
        )
        try:
            client.ping()
        finally:
            client.close()
        return OK
    except Exception:
        # WARNING, not ERROR: this repeats every 30s for the whole outage, and
        # the cache backend's breaker already raises the Redis outage once.
        logger.warning("healthz | channel layer (redis) ping failed", exc_info=True)
        return ERROR


def _check_channels():
    """
    ``"ok"`` | ``"missing"`` | ``"error"`` for the realtime channel layer,
    reused for ``_CHANNELS_TTL_SECONDS``. Never raises.
    """
    global _channels_verdict
    now = time.monotonic()
    with _channels_lock:
        cached = _channels_verdict
    if cached is not None and now - cached[0] < _CHANNELS_TTL_SECONDS:
        return cached[1]

    try:
        verdict = _probe_channels()
    except Exception:
        logger.warning("healthz | channel layer check failed", exc_info=True)
        verdict = ERROR

    with _channels_lock:
        _channels_verdict = (now, verdict)
    return verdict


def reset_channels_check():
    """Forget the cached channel-layer verdict. For tests."""
    global _channels_verdict
    with _channels_lock:
        _channels_verdict = None


def _check_database():
    """True if a connection can be opened and a trivial query answered."""
    try:
        # ensure_connection alone can pass on a connection that was reused from
        # the CONN_MAX_AGE=60 pool and has since been killed server-side, so
        # actually send a statement.
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return True
    except Exception:
        logger.error("healthz | database check failed", exc_info=True)
        return False


def _check_cache():
    """
    True if the cache is actually serving.

    TWO QUESTIONS, BOTH NECESSARY.

    ``cache_is_degraded()`` is the backend's own breaker state. It is the
    authoritative answer now that the backend swallows RedisError: the probe
    below would otherwise sail through a total Redis outage, reporting healthy
    at exactly the moment the truth matters.

    The round trip is still here because the breaker cannot see everything. A
    set that the client buffered and never delivered raises nothing and opens
    no window, and the read back is the only thing that catches it. So: not
    degraded AND the value comes back.

    In production this cache is REDIS_URL; on a checkout with no REDIS_URL it
    is LocMemCache, which has no breaker and round-trips fine — correct,
    because there is nothing to be down.
    """
    if cache_is_degraded():
        # Already logged at ERROR by the backend, once for the whole outage.
        # Logging again per probe would be a line every few seconds forever.
        return False

    try:
        probe = str(id(object()))
        cache.set(_PROBE_KEY, probe, _PROBE_TTL)
        return cache.get(_PROBE_KEY) == probe
    except Exception:
        # The resilient backend does not raise RedisError, so reaching here
        # means something else did — a serialization bug, a misconfiguration.
        # Worth its own line.
        logger.error("healthz | cache (redis) check failed", exc_info=True)
        return False


@never_cache
@require_GET
def healthz(request):
    """
    (Every response also carries ``"channels"``: "ok" | "missing" | "error".)

    GET /healthz → 200 {"status": "ok",       "db": "ok",    "redis": "ok",       "worker": "ok"}
                   200 {"status": "degraded", "db": "ok",    "redis": "degraded", "worker": "unknown"}
                   503 {"status": "degraded", "db": "error", "redis": "ok",       "worker": "stale"}

    THE DATABASE ALONE DECIDES THE STATUS CODE. Postgres is the system of
    record: without it this process can serve nothing and deserves to be
    replaced. Redis is an optimisation the app now runs without, so a dead one
    is reported and not acted on — recycling the container would replace a
    slow service with an equally slow service, having dropped every in-flight
    request to do it.

    ``worker`` IS REPORTED AND NEVER ACTED ON, for a sharper version of the
    same reason. It describes a DIFFERENT PROCESS — the Celery worker, on its
    own Render service — and recycling this web container would not bring that
    one back; it would drop every in-flight request to replace a healthy
    process. A stale worker is also already handled where it does damage:
    ``utils.background_jobs`` runs jobs inline while it lasts, so the product
    keeps working. This line is here so somebody can SEE it.

    ``"unknown"`` is the honest answer in three ordinary situations (fresh
    deploy, flushed Redis, degraded cache) and does NOT mean the worker is
    down — see ``worker_state``. It must not be alerted on as if it did.

    Every check still runs and every one is still reported. A probe that stops
    at the first failure tells you one thing is broken and hides whether the
    others are too.
    """
    db_ok = _check_database()
    cache_ok = _check_cache()
    # Reads one cache key, writes nothing, and cannot raise.
    worker = worker_state()
    # A config check, and for Redis a PING at most every 30s. Reported only:
    # recycling the web service would not give it a REDIS_URL.
    channels = _check_channels()

    # The status WORD covers both components; the status CODE covers only the
    # one Render should act on.
    healthy = db_ok and cache_ok

    if not db_ok:
        # ERROR level, so the Sentry logging integration raises an event —
        # this is the line that pages somebody.
        logger.error(
            "healthz | database unreachable | db=%s | redis=%s",
            ERROR, OK if cache_ok else DEGRADED,
        )
    elif not cache_ok:
        # WARNING, not ERROR: the backend already logged the outage itself at
        # ERROR, once, and /healthz is polled every few seconds — an ERROR
        # here would be a Sentry event per poll for the whole outage.
        logger.warning("healthz | cache degraded, still serving | db=ok")

    return JsonResponse(
        {
            "status": OK if healthy else DEGRADED,
            "db": OK if db_ok else ERROR,
            "redis": OK if cache_ok else DEGRADED,
            # "ok" | "stale" | "unknown". Deliberately NOT folded into
            # ``status`` or the status code: see the docstring.
            "worker": worker,
            # "ok" | "missing" | "error" — the realtime channel layer (chat,
            # live notifications). Never folded into the status code, for the
            # worker's reason: a restart cannot fix a missing REDIS_URL, and
            # Render would recycle the service in a loop.
            "channels": channels,
        },
        status=200 if db_ok else 503,
    )
