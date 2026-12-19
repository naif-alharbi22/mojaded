"""Small DB-backed fixed-window rate limiter for authentication endpoints."""
import ipaddress
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import AuthThrottle


def client_ip(request):
    """Real client IP. X-Forwarded-For is only honoured for the number of
    trusted proxy hops configured in TRUSTED_PROXY_COUNT (counted from the
    right, since each trusted proxy appends the address it saw). Entries to the
    left of that are client-supplied and ignored."""
    remote = request.META.get("REMOTE_ADDR", "") or "unknown"
    hops = getattr(settings, "TRUSTED_PROXY_COUNT", 0)
    if hops <= 0:
        return remote
    parts = [p.strip() for p in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if p.strip()]
    if len(parts) < hops:
        return remote
    candidate = parts[-hops]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return remote


def _get(key, window):
    obj = AuthThrottle.objects.select_for_update().filter(key=key).first()
    if obj and timezone.now() - obj.window_start > timedelta(seconds=window):
        obj.delete()
        return None
    return obj


def is_blocked(key, limit, window):
    with transaction.atomic():
        obj = _get(key, window)
        return bool(obj and obj.count >= limit)


def record_failure(key, window):
    with transaction.atomic():
        obj = _get(key, window)
        if obj is None:
            AuthThrottle.objects.update_or_create(
                key=key, defaults={"count": 1, "window_start": timezone.now()}
            )
        else:
            obj.count += 1
            obj.save(update_fields=["count"])


def reset(key):
    AuthThrottle.objects.filter(key=key).delete()
