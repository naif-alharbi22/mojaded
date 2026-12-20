"""API key lifecycle (create / revoke / authenticate), all activity-logged."""
import hashlib
import hmac
import secrets

from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService

from .models import ApiKey

KEY_PREFIX = "mjd"
LAST_USED_GRANULARITY_SECONDS = 60


def _digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def create_key(organization, name, user=None):
    """Return (ApiKey, plaintext). The plaintext is never retrievable again."""
    name = (name or "").strip()[:100]
    if not name:
        raise ValueError("A key name is required")
    ident = secrets.token_hex(4)
    raw = f"{KEY_PREFIX}_{ident}_{secrets.token_urlsafe(32)}"
    key = ApiKey.objects.create(
        organization=organization, name=name, prefix=f"{KEY_PREFIX}_{ident}",
        key_hash=_digest(raw), created_by=user,
    )
    ActivityLogService.log(
        org_id=organization.id, action=ActivityLog.Action.CREATED,
        entity_type=ActivityLog.EntityType.API_KEY, entity_id=key.pk, user=user,
        metadata={"name": key.name, "prefix": key.prefix},
    )
    return key, raw


def revoke_key(key, user=None):
    if key.revoked_at is not None:
        return key
    key.revoked_at = timezone.now()
    key.save(update_fields=["revoked_at"])
    ActivityLogService.log(
        org_id=key.organization_id, action=ActivityLog.Action.REVOKED,
        entity_type=ActivityLog.EntityType.API_KEY, entity_id=key.pk, user=user,
        metadata={"name": key.name, "prefix": key.prefix,
                  "before": {"revoked": False}, "after": {"revoked": True}},
    )
    return key


def authenticate(raw):
    """Return the active ApiKey for a presented key, or None."""
    parts = (raw or "").split("_")
    if len(parts) < 3 or parts[0] != KEY_PREFIX:
        return None
    key = ApiKey.objects.select_related("organization").filter(
        prefix=f"{parts[0]}_{parts[1]}", revoked_at__isnull=True
    ).first()
    if key is None or not hmac.compare_digest(key.key_hash, _digest(raw)):
        return None
    now = timezone.now()
    if key.last_used_at is None or (now - key.last_used_at).total_seconds() > LAST_USED_GRANULARITY_SECONDS:
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)
        key.last_used_at = now
    return key
