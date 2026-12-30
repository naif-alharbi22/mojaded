"""API key lifecycle (create / revoke / authenticate), all activity-logged."""
import hashlib
import hmac
import secrets

from django.core.cache import cache
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService

from .models import ApiKey

KEY_PREFIX = "mjd"
LAST_USED_GRANULARITY_SECONDS = 60


def _digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def create_key(organization, name, user=None, scope=ApiKey.SCOPE_READ):
    """Return (ApiKey, plaintext). The plaintext is never retrievable again."""
    name = (name or "").strip()[:100]
    if not name:
        raise ValueError("A key name is required")
    if scope not in (ApiKey.SCOPE_READ, ApiKey.SCOPE_WRITE):
        raise ValueError("Invalid key scope")
    ident = secrets.token_hex(4)
    raw = f"{KEY_PREFIX}_{ident}_{secrets.token_urlsafe(32)}"
    key = ApiKey.objects.create(
        organization=organization, name=name, scope=scope, prefix=f"{KEY_PREFIX}_{ident}",
        key_hash=_digest(raw), created_by=user,
    )
    ActivityLogService.log(
        org_id=organization.id, action=ActivityLog.Action.CREATED,
        entity_type=ActivityLog.EntityType.API_KEY, entity_id=key.pk, user=user,
        metadata={"name": key.name, "prefix": key.prefix, "scope": key.scope},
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


FAILED_LOG_WINDOW_SECONDS = 60


def _log_failure(key, reason, ip):
    """Record a failed attempt against a *known* key prefix (so it has an
    organization). Throttled to one entry per key+reason per window so a
    brute-force run cannot flood the log."""
    cache_key = f"api-authfail:{key.pk}:{reason}"
    if not cache.add(cache_key, 1, timeout=FAILED_LOG_WINDOW_SECONDS):
        return
    ActivityLogService.log(
        org_id=key.organization_id, action=ActivityLog.Action.FAILED,
        entity_type=ActivityLog.EntityType.API_KEY, entity_id=key.pk, user=None,
        ip_address=ip if ip and ip != "unknown" else None,
        metadata={"name": key.name, "prefix": key.prefix, "reason": reason},
    )


def authenticate(raw, ip=None):
    """Return the active ApiKey for a presented key, or None. Failed attempts
    that identify a real key (revoked, or wrong secret) are activity-logged."""
    parts = (raw or "").split("_")
    if len(parts) < 3 or parts[0] != KEY_PREFIX:
        return None
    key = ApiKey.objects.select_related("organization").filter(
        prefix=f"{parts[0]}_{parts[1]}"
    ).first()
    if key is None:
        return None
    if not hmac.compare_digest(key.key_hash, _digest(raw)):
        _log_failure(key, "bad_secret", ip)
        return None
    if key.revoked_at is not None:
        _log_failure(key, "revoked", ip)
        return None
    now = timezone.now()
    if key.last_used_at is None or (now - key.last_used_at).total_seconds() > LAST_USED_GRANULARITY_SECONDS:
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)
        key.last_used_at = now
    return key


def actor(key):
    """Identify an API key as the actor of an activity-log entry."""
    return {"type": "api_key", "id": key.pk, "prefix": key.prefix, "name": key.name}


def log_rate_limited(key, method, path, limit, ip=None):
    ActivityLogService.log(
        org_id=key.organization_id, action=ActivityLog.Action.FAILED,
        entity_type=ActivityLog.EntityType.API_KEY, entity_id=key.pk, user=None,
        ip_address=ip if ip and ip != "unknown" else None,
        metadata={"name": key.name, "prefix": key.prefix, "reason": "rate_limited",
                  "actor": actor(key), "method": method, "path": path, "limit": limit},
    )
