import hashlib
import hmac
import secrets

from django.conf import settings
from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils import timezone
from datetime import timedelta

from accounts.permissions import ALL_PERMISSIONS, SYSTEM_ROLES


class Role(models.Model):
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="roles",
    )
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80)
    description = models.CharField(max_length=255, blank=True, default="")
    permissions = models.JSONField(default=list, blank=True)
    is_system = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("organization", "slug")]
        ordering = ["-is_system", "name"]

    def __str__(self):
        return f"{self.name} ({self.organization_id})"

    @property
    def display_name(self):
        from accounts.permissions import SYSTEM_ROLE_DISPLAY
        if self.is_system and self.slug in SYSTEM_ROLE_DISPLAY:
            return SYSTEM_ROLE_DISPLAY[self.slug][0]
        return self.name

    @property
    def display_description(self):
        from accounts.permissions import SYSTEM_ROLE_DISPLAY
        if self.is_system and self.slug in SYSTEM_ROLE_DISPLAY:
            return SYSTEM_ROLE_DISPLAY[self.slug][1]
        return self.description

    def clean_permissions(self):
        valid = set(ALL_PERMISSIONS)
        self.permissions = [p for p in (self.permissions or []) if p in valid]

    def save(self, *args, **kwargs):
        self.clean_permissions()
        super().save(*args, **kwargs)

    @classmethod
    def ensure_system_roles(cls, organization):
        for spec in SYSTEM_ROLES:
            cls.objects.update_or_create(
                organization=organization,
                slug=spec["slug"],
                defaults={
                    "name": spec["name"],
                    "description": spec["description"],
                    "permissions": list(spec["permissions"]),
                    "is_system": True,
                },
            )


class User(AbstractUser):
    image = models.ImageField(upload_to="profile_images/", null=True, blank=True)
    organization = models.ForeignKey("organizations.Organization", on_delete=models.CASCADE, null=True, blank=True)
    role = models.ForeignKey(
        Role,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )


class AuthThrottle(models.Model):
    """Fixed-window failure counter for rate limiting auth endpoints (DB-backed so it
    is shared across gunicorn workers)."""

    key = models.CharField(max_length=128, unique=True)
    count = models.PositiveIntegerField(default=0)
    window_start = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"{self.key}:{self.count}"


class PasswordResetCode(models.Model):
    MAX_ATTEMPTS = 5

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reset_codes")
    code_hash = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)

    @staticmethod
    def hash_code(code):
        return hmac.new(
            settings.SECRET_KEY.encode(), f"pwreset:{code}".encode(), hashlib.sha256
        ).hexdigest()

    def matches(self, code):
        return hmac.compare_digest(self.code_hash, self.hash_code(code))

    def is_valid(self):
        return (
            not self.used
            and self.attempts < self.MAX_ATTEMPTS
            and timezone.now() < self.expires_at
        )

    @classmethod
    def create_for_user(cls, user, ttl_minutes=10):
        """Returns (instance, plaintext_code). Only the hash is stored."""
        cls.objects.filter(user=user, used=False).update(used=True)
        code = f"{secrets.randbelow(1000000):06d}"
        obj = cls.objects.create(
            user=user,
            code_hash=cls.hash_code(code),
            expires_at=timezone.now() + timedelta(minutes=ttl_minutes),
        )
        return obj, code


class TwoFactorDevice(models.Model):
    """TOTP device. The secret is stored encrypted (see accounts.twofactor)."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="two_factor")
    secret_encrypted = models.TextField()
    confirmed = models.BooleanField(default=False)
    last_used_step = models.BigIntegerField(default=0)  # replay protection
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"2fa:{self.user_id}:{'on' if self.confirmed else 'pending'}"


class RecoveryCode(models.Model):
    """Single-use recovery code; only a hash is stored."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="recovery_codes")
    code_hash = models.CharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)

    @staticmethod
    def hash_code(code):
        normalized = code.strip().replace("-", "").lower()
        return hmac.new(
            settings.SECRET_KEY.encode(), f"recovery:{normalized}".encode(), hashlib.sha256
        ).hexdigest()


class UserSession(models.Model):
    """Tracks a login session so the user can see and revoke it."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="login_sessions")
    session_key = models.CharField(max_length=40, unique=True)
    user_agent = models.CharField(max_length=255, blank=True, default="")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-last_seen"]


class Invitation(models.Model):
    """Single-use, expiring invitation to join an organization with a given role.
    Only a hash of the token is stored."""

    TTL_DAYS = 7

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="invitations")
    email = models.EmailField()
    role = models.ForeignKey(Role, on_delete=models.CASCADE, related_name="invitations")
    language = models.CharField(max_length=2, default="ar")
    token_hash = models.CharField(max_length=64, unique=True)
    invited_by = models.ForeignKey(
        User, null=True, on_delete=models.SET_NULL, related_name="sent_invitations")
    accepted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="accepted_invitations")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def hash_token(token):
        return hmac.new(settings.SECRET_KEY.encode(), f"invite:{token}".encode(),
                        hashlib.sha256).hexdigest()

    @property
    def is_pending(self):
        return (self.accepted_at is None and self.revoked_at is None
                and timezone.now() < self.expires_at)
