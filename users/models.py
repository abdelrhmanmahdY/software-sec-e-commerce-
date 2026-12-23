from django.contrib.auth.models import User
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver


class UserProfile(models.Model):
    class Role(models.TextChoices):
        USER = "user", "Standard User"
        STAFF = "staff", "Staff"
        ADMIN = "admin", "Administrator"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    role = models.CharField(
        max_length=16,
        choices=Role.choices,
        default=Role.USER,
        db_index=True,
    )
    store_credit = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    email_confirmed = models.BooleanField(default=False)
    totp_secret = models.CharField(max_length=255, blank=True, default="")
    totp_enabled = models.BooleanField(default=False)
    last_totp_counter = models.BigIntegerField(
        null=True,
        blank=True,
        editable=False,
    )
    recovery_codes = models.JSONField(
        default=list,
        blank=True,
        editable=False,
    )

    def __str__(self):
        return f"{self.user.username} profile ({self.role})"

    @staticmethod
    def role_from_user_flags(user) -> str:
        if getattr(user, "is_superuser", False):
            return UserProfile.Role.ADMIN
        if getattr(user, "is_staff", False):
            return UserProfile.Role.STAFF
        return UserProfile.Role.USER

    @property
    def has_totp_configured(self) -> bool:
        return bool(self.totp_enabled and self.totp_secret)

    def get_totp_secret(self) -> str:
        from .totp import decrypt_totp_secret
        return decrypt_totp_secret(self.totp_secret)

    def set_totp_secret(self, plain_secret: str) -> None:
        from .totp import encrypt_totp_secret
        self.totp_secret = encrypt_totp_secret(plain_secret) if plain_secret else ""


def get_user_role(user) -> str:
    """Resolve the authoritative role ('admin', 'staff', or 'user') for a user."""
    if user is None or not getattr(user, "is_authenticated", False):
        return ""
    if getattr(user, "is_superuser", False):
        return str(UserProfile.Role.ADMIN.value)
    if getattr(user, "is_staff", False):
        return str(UserProfile.Role.STAFF.value)
    return str(UserProfile.Role.USER.value)


def sync_user_role(user: User, role: str) -> str:
    """Apply one of ('user', 'staff', 'admin') consistently across User flags and UserProfile."""
    valid_roles = {choice.value for choice in UserProfile.Role}
    if role not in valid_roles:
        raise ValueError(f"Unsupported role: {role!r}")

    if role == UserProfile.Role.ADMIN:
        user.is_staff = True
        user.is_superuser = True
    elif role == UserProfile.Role.STAFF:
        user.is_staff = True
        user.is_superuser = False
    else:
        user.is_staff = False
        user.is_superuser = False

    user.save(update_fields=["is_staff", "is_superuser"])
    profile, _ = UserProfile.objects.get_or_create(user=user, defaults={"role": role})
    if profile.role != role:
        profile.role = role
        profile.save(update_fields=["role"])
    # Keep the reverse OneToOne relation cache on `user` in sync in memory.
    user.profile = profile
    return role


class Coupon(models.Model):
    code = models.CharField(max_length=50, unique=True)
    discount_percent = models.PositiveIntegerField(default=10)
    active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(blank=True, null=True)

    def __str__(self):
        return self.code


class CouponUsage(models.Model):
    """Tracks per-user coupon redemptions to prevent replay/reuse."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="coupon_usages")
    coupon = models.ForeignKey(Coupon, on_delete=models.CASCADE, related_name="usages")
    used_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "coupon"], name="unique_user_coupon_usage")
        ]

    def __str__(self):
        return f"{self.user.username} used {self.coupon.code}"


class NewsletterSubscriber(models.Model):
    email = models.EmailField(unique=True)
    subscribed_at = models.DateTimeField(auto_now_add=True)
    coupon_code = models.CharField(max_length=50, blank=True)

    def __str__(self):
        return self.email


@receiver(post_save, sender=User)
def create_or_update_user_profile(sender, instance, created, **kwargs):
    expected_role = UserProfile.role_from_user_flags(instance)
    if created:
        UserProfile.objects.create(user=instance, role=expected_role)
    else:
        profile, _ = UserProfile.objects.get_or_create(
            user=instance,
            defaults={"role": expected_role},
        )
        if profile.role != expected_role:
            UserProfile.objects.filter(pk=profile.pk).update(role=expected_role)
            profile.role = expected_role
        instance.profile = profile
