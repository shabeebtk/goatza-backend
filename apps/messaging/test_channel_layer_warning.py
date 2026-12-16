"""
Production without REDIS_URL: chat and live notifications have no channel
layer, and nothing in a request fails loudly — messages just never arrive. So
the messaging app says it once per process at CRITICAL, where Sentry raises
it the moment a deploy comes up broken. (Under DEBUG with no REDIS_URL,
settings uses the in-memory layer instead and nothing is logged.)
"""

from django.apps import apps
from django.test import SimpleTestCase, override_settings


class ChannelLayerWarningTests(SimpleTestCase):

    def _ready(self):
        apps.get_app_config("messaging").ready()

    @override_settings(CHANNEL_LAYER_REDIS_MISSING=True)
    def test_a_missing_redis_url_is_logged_at_critical(self):
        with self.assertLogs("apps.messaging.apps", level="CRITICAL") as logs:
            self._ready()

        self.assertIn("REDIS_URL is not set", logs.output[0])

    @override_settings(CHANNEL_LAYER_REDIS_MISSING=False)
    def test_nothing_is_logged_when_redis_is_configured(self):
        with self.assertNoLogs("apps.messaging.apps", level="CRITICAL"):
            self._ready()
