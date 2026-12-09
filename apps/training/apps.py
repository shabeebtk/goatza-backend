from django.apps import AppConfig


class TrainingConfig(AppConfig):
    name = 'apps.training'
    label = 'training'
    verbose_name = 'Training'

    def ready(self):
        # Deleting a media row deletes its R2 objects after commit.
        from apps.training import signals  # noqa: F401
