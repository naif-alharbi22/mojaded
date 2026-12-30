from django.db import models
from django.utils import timezone

from common.managers import TenantManager

WEBHOOK_EVENTS = [
    "invoice.issued",
    "invoice.paid",
    "credit_note.issued",
    "payment.failed",
    "subscription.created",
    "subscription.cancelled",
    "subscription.renewed",
]


class ApiKey(models.Model):
    """Organization-scoped read-only API key. Only a SHA-256 digest is stored;
    the plaintext is shown exactly once, at creation."""
    objects = TenantManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="api_keys"
    )
    SCOPE_READ, SCOPE_WRITE = "read", "write"
    SCOPE_CHOICES = [(SCOPE_READ, "Read"), (SCOPE_WRITE, "Read & write")]

    name = models.CharField(max_length=100)
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=SCOPE_READ)
    prefix = models.CharField(max_length=12, unique=True, editable=False)
    key_hash = models.CharField(max_length=64, editable=False)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]

    @property
    def is_active(self):
        return self.revoked_at is None

    @property
    def can_write(self):
        return self.scope == self.SCOPE_WRITE

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"


class IdempotencyRecord(models.Model):
    """Stored response of a successful API write, replayed for a repeated
    ``Idempotency-Key`` (same body) and used to detect key reuse (different body)."""
    objects = TenantManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="idempotency_records"
    )
    api_key = models.ForeignKey(ApiKey, on_delete=models.CASCADE, related_name="idempotency_records")
    key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField()
    response_body = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["organization", "key"], name="uniq_idempotency_key_per_org")]


class WebhookEndpoint(models.Model):
    objects = TenantManager()

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="webhook_endpoints"
    )
    url = models.URLField(max_length=500)
    secret = models.CharField(max_length=80, editable=False)
    events = models.JSONField(default=list)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]

    def subscribes_to(self, event):
        return self.is_active and (not self.events or event in self.events)


class WebhookDelivery(models.Model):
    """One event queued for one endpoint, with its retry state (the delivery log)."""
    objects = TenantManager()

    PENDING, SUCCEEDED, FAILED = "pending", "succeeded", "failed"
    STATUS_CHOICES = [(PENDING, "Pending"), (SUCCEEDED, "Succeeded"), (FAILED, "Failed")]

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="webhook_deliveries"
    )
    endpoint = models.ForeignKey(WebhookEndpoint, on_delete=models.CASCADE, related_name="deliveries")
    event = models.CharField(max_length=40)
    payload = models.JSONField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
