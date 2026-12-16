import logging

from django.apps import AppConfig
from django.conf import settings

logger = logging.getLogger(__name__)


class MessagingConfig(AppConfig):
    name = 'apps.messaging'
    label = 'messaging'

    def ready(self):
        # Chat and live notifications ride the channel layer, and in
        # production that layer is Redis or nothing. Settings cannot log this
        # itself (LOGGING is not configured yet while it is being read), so it
        # is said here, once per process, at CRITICAL so Sentry raises it the
        # moment a deploy comes up without REDIS_URL — rather than the first
        # person who finds chat stuck on "Reconnecting…". See CHANNEL_LAYERS.
        if getattr(settings, "CHANNEL_LAYER_REDIS_MISSING", False):
            logger.critical(
                "REDIS_URL is not set — chat and live notifications will not work"
            )
