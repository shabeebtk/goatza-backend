"""
GET /healthz — the Render liveness probe.

The load-bearing test in this file is
``test_the_probe_is_not_throttled_by_the_anon_budget``: everything else can be
re-derived from the view, but the whole reason /healthz is a plain Django view
instead of a ``PublicAPIView`` is that DRF's anon throttle could start
answering 429 to a probe polling on a 10s interval — and Render reads a 429 as
"unhealthy" and recycles the instance. A test that only asserts one 200 would
pass just as happily against a throttled endpoint.

The failure cases patch the view's OWN references to ``cache`` and
``connection`` rather than the real backends: the point under test is that the
view degrades, not that Django's Redis client raises what we think it raises.

ONLY THE DATABASE DECIDES THE STATUS CODE. That changed when the cache became
resilient (core/cache/resilient.py): the app now serves without Redis, so
answering 503 over it would have Render recycle a container that is working,
and replace it with one equally unable to reach Redis. A degraded cache is
therefore a named component at 200. An unreachable Postgres is still a 503,
because without it this process can serve nothing.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from core.views import health_views
from utils.background_jobs import WORKER_LAST_SEEN_KEY

HEALTH_URL = "/healthz"

# The worker field is read out of the cache, so the cache has to round-trip for
# these to mean anything. LocMemCache makes them independent of whether the
# developer has REDIS_URL set and Redis actually running.
LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "healthz-worker-tests",
    }
}

# The `channels` field reads CHANNEL_LAYERS, which depends on the machine's
# DEBUG and REDIS_URL. The in-memory layer pins it to "ok" so the exact bodies
# below don't change with the developer's .env; ChannelsHealthzTests covers
# the other answers.
IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
REDIS_LAYER = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": [{"address": "redis://example.invalid:6379/0"}]},
    }
}


@override_settings(CACHES=LOCMEM, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class HealthzTests(TestCase):

    def setUp(self):
        health_views.reset_channels_check()

    # =================================================================
    # HEALTHY
    # =================================================================

    def test_both_components_healthy_is_a_200(self):
        # The test database is real and the cache is LocMemCache under the test
        # settings, so this is the genuine both-up path.
        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.json(),
            # "worker" is "unknown" because no heartbeat has been written in
            # this process — which is NOT a failure and must not read as one.
            # WorkerHeartbeatHealthzTests below pins all three worker states.
            {
                "status": "ok", "db": "ok", "redis": "ok",
                "worker": "unknown", "channels": "ok",
            },
        )

    def test_the_probe_needs_no_authorization_header(self):
        # The whole point. A caller with no token, no cookie and no actor
        # headers must reach this — anything that makes it 401 makes Render
        # restart a perfectly healthy service.
        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)

    def test_the_probe_is_not_throttled_by_the_anon_budget(self):
        # One request past DRF's 'anon' budget must still be a 200 — which it
        # is only because this view never enters DRF at all. Read from settings,
        # so raising the rate can't leave this test passing without testing it.
        rate = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["anon"]
        over_budget = int(rate.split("/")[0]) + 1

        statuses = {
            self.client.get(HEALTH_URL).status_code for _ in range(over_budget)
        }

        self.assertEqual(statuses, {200})

    def test_the_response_is_not_cacheable(self):
        # A proxy or a CDN that cached a 200 would keep reporting "up" for the
        # life of the entry, which is exactly the outage nobody notices.
        res = self.client.get(HEALTH_URL)

        self.assertIn("no-cache", res.headers.get("Cache-Control", ""))

    # =================================================================
    # DEGRADED
    # =================================================================

    def test_a_broken_cache_is_a_200_naming_redis(self):
        """
        REPORTED, NOT ACTED ON. The body says the cache is degraded so a human
        or a dashboard can see it; the 200 is what stops Render killing a
        container that is still serving every request it is given.
        """
        broken = MagicMock()
        broken.set.side_effect = ConnectionError("redis is gone")

        with patch("core.views.health_views.cache", broken):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.json(),
            {
                "status": "degraded", "db": "ok",
                "redis": "degraded", "worker": "unknown", "channels": "ok",
            },
        )

    def test_a_cache_that_loses_the_value_is_also_degraded(self):
        # The silent failure the round trip exists to catch: set() returns
        # cleanly, the value never comes back. No exception is raised anywhere,
        # so the backend's breaker never opens and this is the ONLY thing that
        # would notice.
        broken = MagicMock()
        broken.set.return_value = None
        broken.get.return_value = None

        with patch("core.views.health_views.cache", broken):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["redis"], "degraded")

    def test_a_broken_database_is_a_503_naming_db(self):
        broken = MagicMock()
        broken.cursor.side_effect = Exception("could not connect to server")

        with patch("core.views.health_views.connection", broken):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 503)
        self.assertEqual(
            res.json(),
            {
                "status": "degraded", "db": "error",
                "redis": "ok", "worker": "unknown", "channels": "ok",
            },
        )

    def test_one_failure_does_not_mask_the_other_component(self):
        """
        Both down must report BOTH down.

        A probe that short-circuits on the first failure tells you Redis is
        gone and leaves you guessing about the database — the two checks are
        deliberately independent.
        """
        broken_cache = MagicMock()
        broken_cache.set.side_effect = ConnectionError("redis is gone")
        broken_db = MagicMock()
        broken_db.cursor.side_effect = Exception("could not connect to server")

        with patch("core.views.health_views.cache", broken_cache), \
                patch("core.views.health_views.connection", broken_db):
            res = self.client.get(HEALTH_URL)

        # The DATABASE is what makes this a 503; the cache rides along in the
        # body so a reader is not left guessing about it.
        self.assertEqual(res.status_code, 503)
        self.assertEqual(
            res.json(),
            {
                "status": "degraded", "db": "error",
                "redis": "degraded", "worker": "unknown", "channels": "ok",
            },
        )

    def test_no_exception_detail_reaches_the_body(self):
        # This URL is open to the internet. The connection string, the host and
        # the driver's error text stay in the log.
        broken = MagicMock()
        broken.cursor.side_effect = Exception(
            "FATAL: password authentication failed for user 'goatza'"
        )

        with patch("core.views.health_views.connection", broken):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(
            sorted(res.json().keys()),
            ["channels", "db", "redis", "status", "worker"],
        )
        self.assertNotIn("password", res.content.decode())


@override_settings(
    CACHES=LOCMEM, CELERY_WORKER_STALE_AFTER=180, CHANNEL_LAYERS=IN_MEMORY_LAYER
)
class WorkerHeartbeatHealthzTests(TestCase):
    """
    The ``worker`` component: reported in every state, acted on in none.

    A DEAD WORKER IS NOT THIS CONTAINER'S FAULT AND NOT ITS FIX. It is a
    different process on a different Render service; answering non-200 here
    would have Render recycle a healthy web container, drop every in-flight
    request to do it, and still not bring the worker back. The job backlog is
    already handled where it does damage — utils.background_jobs runs jobs
    inline while the heartbeat is stale — so this field exists to be SEEN.
    """

    def setUp(self):
        cache.clear()
        health_views.reset_channels_check()

    def _write_heartbeat(self, age_seconds):
        cache.set(
            WORKER_LAST_SEEN_KEY,
            (timezone.now() - timedelta(seconds=age_seconds)).isoformat(),
            timeout=None,
        )

    def test_a_fresh_heartbeat_reports_ok(self):
        self._write_heartbeat(age_seconds=5)

        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["worker"], "ok")
        self.assertEqual(res.json()["status"], "ok")

    def test_a_stale_worker_is_reported_at_200_and_does_not_degrade_the_status(self):
        # The load-bearing assertion in this file for the worker field.
        self._write_heartbeat(age_seconds=400)

        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["worker"], "stale")
        self.assertEqual(res.json()["status"], "ok")

    def test_no_heartbeat_is_unknown_at_200(self):
        # A fresh deploy and a flushed Redis both look like this, and neither
        # is a dead worker. It must not be alerted on as if it were.
        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["worker"], "unknown")
        self.assertEqual(res.json()["status"], "ok")

    def test_the_status_code_still_comes_from_the_database_alone(self):
        self._write_heartbeat(age_seconds=400)
        broken = MagicMock()
        broken.cursor.side_effect = Exception("could not connect to server")

        for state, age in (("ok", 5), ("stale", 400)):
            with self.subTest(worker=state):
                self._write_heartbeat(age_seconds=age)

                healthy = self.client.get(HEALTH_URL)
                self.assertEqual(healthy.status_code, 200)
                self.assertEqual(healthy.json()["worker"], state)

                with patch("core.views.health_views.connection", broken):
                    sick = self.client.get(HEALTH_URL)

                # 503 because of Postgres, never because of the worker.
                self.assertEqual(sick.status_code, 503)
                self.assertEqual(sick.json()["worker"], state)

    def test_a_dead_cache_makes_the_worker_unknown_not_stale(self):
        """
        The probe is polled every few seconds forever, so the worker check has
        to be unable to break it. It cannot: ``worker_state`` swallows its own
        cache failures and answers "unknown", which is also the honest answer —
        a web process that cannot reach Redis knows nothing about the worker,
        and must not guess "stale" and inline every job in the fleet.
        """
        broken = MagicMock()
        broken.get.side_effect = ConnectionError("redis is gone")
        broken.set.side_effect = ConnectionError("redis is gone")

        with patch("core.views.health_views.cache", broken),                 patch("utils.background_jobs.cache", broken):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["worker"], "unknown")
        self.assertEqual(res.json()["redis"], "degraded")


@override_settings(CACHES=LOCMEM)
class ChannelsHealthzTests(TestCase):
    """
    The ``channels`` field: chat and live notifications need the Redis channel
    layer, and without it they fail silently (messages never arrive), so the
    probe says so. Like ``worker`` it is REPORTED, never acted on: the status
    code still comes from the database alone.
    """

    def setUp(self):
        health_views.reset_channels_check()
        self.addCleanup(health_views.reset_channels_check)

    @override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
    def test_the_in_memory_layer_is_ok(self):
        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["channels"], "ok")

    @override_settings(
        CHANNEL_LAYERS={
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {"hosts": [{"address": ""}]},
            }
        }
    )
    def test_a_redis_layer_with_no_address_is_missing(self):
        # Production without REDIS_URL: the layer is configured, with nowhere
        # to connect. Reported, and still a 200.
        res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["channels"], "missing")
        self.assertEqual(res.json()["status"], "ok")

    @override_settings(CHANNEL_LAYERS=REDIS_LAYER)
    def test_a_redis_that_does_not_answer_is_an_error_at_200(self):
        client = MagicMock()
        client.ping.side_effect = ConnectionError("no route to host")

        with patch("redis.Redis.from_url", return_value=client) as from_url:
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["channels"], "error")
        # Bounded: a blackholed Redis must not hold the probe open.
        kwargs = from_url.call_args.kwargs
        self.assertEqual(kwargs["socket_connect_timeout"], 1)
        self.assertEqual(kwargs["socket_timeout"], 1)
        client.close.assert_called_once()

    @override_settings(CHANNEL_LAYERS=REDIS_LAYER)
    def test_a_redis_that_answers_is_ok(self):
        client = MagicMock()
        client.ping.return_value = True

        with patch("redis.Redis.from_url", return_value=client):
            res = self.client.get(HEALTH_URL)

        self.assertEqual(res.json()["channels"], "ok")

    @override_settings(CHANNEL_LAYERS=REDIS_LAYER)
    def test_the_verdict_is_reused_for_thirty_seconds(self):
        # Render polls every few seconds; one PING per poll would spend the
        # Upstash allowance chat itself needs.
        client = MagicMock()
        client.ping.return_value = True

        with patch("redis.Redis.from_url", return_value=client) as from_url:
            for _ in range(5):
                self.client.get(HEALTH_URL)

        self.assertEqual(from_url.call_count, 1)

    @override_settings(CHANNEL_LAYERS=REDIS_LAYER)
    def test_the_verdict_is_probed_again_after_it_expires(self):
        client = MagicMock()
        client.ping.return_value = True

        with patch("redis.Redis.from_url", return_value=client) as from_url, \
                patch("core.views.health_views.time.monotonic") as clock:
            clock.return_value = 1000.0
            self.client.get(HEALTH_URL)
            clock.return_value = 1000.0 + 31
            self.client.get(HEALTH_URL)

        self.assertEqual(from_url.call_count, 2)

    @override_settings(CHANNEL_LAYERS=REDIS_LAYER)
    def test_a_channels_failure_never_changes_the_status_code(self):
        client = MagicMock()
        client.ping.side_effect = ConnectionError("down")
        broken_db = MagicMock()
        broken_db.cursor.side_effect = Exception("could not connect to server")

        with patch("redis.Redis.from_url", return_value=client):
            healthy = self.client.get(HEALTH_URL)
            health_views.reset_channels_check()
            with patch("core.views.health_views.connection", broken_db):
                sick = self.client.get(HEALTH_URL)

        self.assertEqual(healthy.status_code, 200)
        self.assertEqual(healthy.json()["status"], "ok")
        self.assertEqual(sick.status_code, 503)
        self.assertEqual(sick.json()["channels"], "error")
