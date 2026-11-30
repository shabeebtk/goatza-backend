from rest_framework import serializers
from apps.organization.serializers.organization_serializers import OrganizationMiniSerializer
from apps.accounts.serializers.user_serializers import UserMiniSerializer


class ActorMiniSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    username = serializers.CharField()
    name = serializers.CharField()
    avatar = serializers.CharField(allow_blank=True)
    type = serializers.CharField()
    # The Pro badge: a column on the row already loaded (apps.billing).
    is_pro = serializers.BooleanField()

    def to_representation(self, obj):
        # USER
        if hasattr(obj, "email"):
            return {
                "id": str(obj.id),
                "username": obj.username,
                "name": getattr(obj.profile, "name", "") if hasattr(obj, "profile") else "",
                "avatar": getattr(obj.profile, "profile_photo", "") if hasattr(obj, "profile") else "",
                "type": "user",
                "is_pro": getattr(obj, "is_pro", False),
            }

        # ORGANIZATION
        return {
            "id": str(obj.id),
            "username": obj.username,
            "name": obj.name,
            "avatar": getattr(obj.profile, "logo", "") if hasattr(obj, "profile") else "",
            "type": "organization",
            "is_pro": getattr(obj, "is_pro", False),
        }