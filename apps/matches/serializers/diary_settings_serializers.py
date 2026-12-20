"""
Shaping for the player's match diary settings.

One writable field and three derived ones. The split matters: the streak
counters are FACTS about the player's matches, maintained by
``MatchService.recompute_streak``. A settings endpoint that could set them would
turn them into a claim, and a claim is worth nothing on a screen whose whole
value is that the number was earned.
"""

from rest_framework import serializers

from apps.matches.models import MatchDiarySettings
from apps.matches.services.diary_settings_services import should_prompt_showcase
from apps.streaks.services.streak_service import StreakService


class MatchDiarySettingsSerializer(serializers.ModelSerializer):
    """What the settings screen reads back, from GET and from PATCH alike."""

    # The EFFECTIVE current streak (StreakService): a stored count goes stale
    # when nobody writes for a fortnight. The stored row is the fallback while
    # the player has no ActivityStreak yet. Same key, same shape (an int).
    current_streak_weeks = serializers.SerializerMethodField()
    should_prompt_showcase = serializers.SerializerMethodField()

    class Meta:
        model = MatchDiarySettings
        fields = [
            "showcase_summary",
            "showcase_prompt_dismissed_at",
            "should_prompt_showcase",
            "current_streak_weeks",
            "longest_streak_weeks",
            "last_logged_at",
            "updated_at",
        ]
        read_only_fields = [
            "showcase_prompt_dismissed_at",
            "current_streak_weeks",
            "longest_streak_weeks",
            "last_logged_at",
            "updated_at",
        ]

    def get_should_prompt_showcase(self, obj) -> bool:
        return should_prompt_showcase(obj)

    def get_current_streak_weeks(self, obj) -> int:
        current, _ = StreakService.effective_values(
            obj.user, obj.current_streak_weeks, obj.longest_streak_weeks
        )
        return current


class MatchDiarySettingsUpdateSerializer(serializers.Serializer):
    """
    PATCH body.

    ``showcase_summary`` is optional and has no default: an empty body must be
    rejected rather than silently writing False and switching a player's
    showcase off. The service rejects it too — this is the earlier of the two
    gates, not the only one.
    """

    showcase_summary = serializers.BooleanField(required=False)
    # "Not now" on the diary's one-time card. Only ever true: there is no way
    # to ask to be asked again.
    dismiss_showcase_prompt = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Nothing to update. Send showcase_summary."
            )
        return attrs
