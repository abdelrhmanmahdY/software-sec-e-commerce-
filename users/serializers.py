from django.contrib.auth import password_validation
from django.contrib.auth.models import User
from rest_framework import serializers

from .policies import get_user_policy_summary


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    class Meta:
        model = User
        fields = ["username", "email", "password"]

    def validate_password(self, value):
        user = User(
            username=self.initial_data.get("username", ""),
            email=self.initial_data.get("email", ""),
        )
        password_validation.validate_password(value, user=user)
        return value

    def create(self, validated_data):
        user = User.objects.create_user(
            username=validated_data["username"],
            email=validated_data["email"],
            password=validated_data["password"],
            is_active=False,
        )
        return user


class UserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    clearance = serializers.SerializerMethodField()
    totp_enabled = serializers.SerializerMethodField()
    allowed_actions = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "clearance",
            "totp_enabled",
            "allowed_actions",
        ]
        read_only_fields = fields

    def get_role(self, obj):
        return get_user_policy_summary(obj)["role"]

    def get_clearance(self, obj):
        return get_user_policy_summary(obj)["clearance"]

    def get_totp_enabled(self, obj):
        profile = getattr(obj, "profile", None)
        return bool(profile and profile.has_totp_configured)

    def get_allowed_actions(self, obj):
        return get_user_policy_summary(obj)["allowed_actions"]
