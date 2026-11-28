from django.apps import AppConfig


class BillingConfig(AppConfig):
    name = 'apps.billing'
    label = 'billing'
    verbose_name = 'Plans & billing'

    def ready(self):
        # Connects the signals that clear the caches and re-sync the Pro badge
        # after an admin or shell edit.
        from apps.billing import signals  # noqa: F401
