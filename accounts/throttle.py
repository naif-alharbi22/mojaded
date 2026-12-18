"""Small DB-backed fixed-window rate limiter for authentication endpoints."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from accounts.models import AuthThrottle


def client_ip(request):
    return request.META.get("REMOTE_ADDR", "") or "unknown"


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
