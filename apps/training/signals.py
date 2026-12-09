"""
Deleting an ExerciseMedia row — on its own, from the admin, or by an
exercise's cascade — deletes its R2 objects after commit
(``ExerciseMediaService.delete_objects`` → ``enqueue(delete_keys)``).
"""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from apps.training.models import ExerciseMedia
from apps.training.services.media_service import ExerciseMediaService


@receiver(post_delete, sender=ExerciseMedia)
def delete_media_objects(sender, instance, **kwargs):
    ExerciseMediaService.delete_objects(instance)
