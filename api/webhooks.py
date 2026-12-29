"""Outbound webhooks: signed deliveries, retries with backoff, delivery log."""
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
import urllib.error
import urllib.request
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService

from . import serializers
from .models import WEBHOOK_EVENTS, WebhookDelivery, WebhookEndpoint

logger = logging.getLogger(__name__)

# Delay before attempt N+1 (seconds); a delivery gets len(BACKOFF)+1 attempts in total.
BACKOFF_SECONDS = (60, 300, 1800, 7200, 43200)
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
TIMEOUT_SECONDS = 5
SIGNATURE_HEADER = "X-Mujaddid-Signature"


class WebhookConfigError(ValueError):
    pass


def sign(secret, timestamp, body):
    """`t=<unix>,v1=<hex hmac-sha256 of "<t>.<body>">` — receivers recompute and compare."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify(secret, header, body, tolerance=300, now=None):
    """Reference verifier for receivers (also used by the tests)."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs((now or time.time()) - ts) > tolerance:
        return False
    return hmac.compare_digest(sign(secret, ts, body), header)


def validate_url(url):
    """https only, and never a private/loopback/link-local target (SSRF guard)."""
    parsed = urlparse(url or "")
    allow_private = getattr(settings, "WEBHOOK_ALLOW_PRIVATE_TARGETS", False)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise WebhookConfigError("Webhook URL must be an http(s) URL")
    if parsed.scheme != "https" and not allow_private:
        raise WebhookConfigError("Webhook URL must use https")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise WebhookConfigError("Webhook host cannot be resolved")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise WebhookConfigError("Webhook URL must not point to a private address")


def create_endpoint(organization, url, events, user=None):
    url = (url or "").strip()
    validate_url(url)
    events = [e for e in (events or []) if e in WEBHOOK_EVENTS]
    endpoint = WebhookEndpoint.objects.create(
        organization=organization, url=url, secret=f"whsec_{secrets.token_urlsafe(32)}",
        events=events, created_by=user,
    )
    ActivityLogService.log(
        org_id=organization.id, action=ActivityLog.Action.CREATED,
        entity_type=ActivityLog.EntityType.WEBHOOK_ENDPOINT, entity_id=endpoint.pk, user=user,
        metadata={"url": url, "events": events},
    )
    return endpoint


def update_endpoint(endpoint, url, events, is_active=True, user=None):
    """Change URL / events / active flag (the secret is never touched). Logged with before/after."""
    url = (url or "").strip()
    validate_url(url)
    events = [e for e in (events or []) if e in WEBHOOK_EVENTS]
    before = {"url": endpoint.url, "events": endpoint.events, "is_active": endpoint.is_active}
    after = {"url": url, "events": events, "is_active": bool(is_active)}
    if before == after:
        return endpoint
    endpoint.url, endpoint.events, endpoint.is_active = url, events, bool(is_active)
    endpoint.save(update_fields=["url", "events", "is_active"])
    ActivityLogService.log(
        org_id=endpoint.organization_id, action=ActivityLog.Action.UPDATED,
        entity_type=ActivityLog.EntityType.WEBHOOK_ENDPOINT, entity_id=endpoint.pk, user=user,
        metadata={"url": url, "before": before, "after": after},
    )
    return endpoint


def delete_endpoint(endpoint, user=None):
    """Remove the endpoint and its delivery log; the deletion itself stays in the activity log."""
    pk, org_id, url = endpoint.pk, endpoint.organization_id, endpoint.url
    with transaction.atomic():
        endpoint.delete()
        ActivityLogService.log(
            org_id=org_id, action=ActivityLog.Action.DELETED,
            entity_type=ActivityLog.EntityType.WEBHOOK_ENDPOINT, entity_id=pk, user=user,
            metadata={"url": url},
        )


def disable_endpoint(endpoint, user=None):
    if not endpoint.is_active:
        return endpoint
    endpoint.is_active = False
    endpoint.save(update_fields=["is_active"])
    ActivityLogService.log(
        org_id=endpoint.organization_id, action=ActivityLog.Action.UPDATED,
        entity_type=ActivityLog.EntityType.WEBHOOK_ENDPOINT, entity_id=endpoint.pk, user=user,
        metadata={"url": endpoint.url, "before": {"is_active": True}, "after": {"is_active": False}},
    )
    return endpoint


def emit(organization_id, event, data):
    """Queue `event` for every active endpoint of the organization subscribed to it.

    Rows are written inside the caller's transaction; a best-effort first attempt
    runs once it commits. Anything that fails is retried by `deliver_due()`.
    """
    assert event in WEBHOOK_EVENTS, event
    endpoints = [
        e for e in WebhookEndpoint.objects.filter(organization_id=organization_id, is_active=True)
        if e.subscribes_to(event)
    ]
    created = []
    for endpoint in endpoints:
        created.append(WebhookDelivery.objects.create(
            organization_id=organization_id, endpoint=endpoint, event=event,
            payload={"event": event, "organization_id": organization_id,
                     "created_at": timezone.now().isoformat(), "data": data},
        ))
    for delivery in created:
        transaction.on_commit(lambda pk=delivery.pk: _first_attempt(pk))
    return created


def _first_attempt(pk):
    try:
        delivery = WebhookDelivery.objects.select_related("endpoint").get(pk=pk)
        attempt(delivery)
    except Exception:  # never let a webhook break the business operation
        logger.exception("webhook first attempt failed for delivery %s", pk)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(url, body, headers):
    """Return the HTTP status code (redirects are not followed)."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def attempt(delivery):
    """Make one delivery attempt, record the outcome and schedule a retry on failure.

    2xx = success; 5xx, 429, redirects and network errors are retried with backoff;
    other 4xx are permanent failures.
    """
    if delivery.status != WebhookDelivery.PENDING:
        return delivery
    endpoint = delivery.endpoint
    body = json.dumps(delivery.payload, separators=(",", ":"), sort_keys=True).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mujaddid-Webhooks/1",
        "X-Mujaddid-Event": delivery.event,
        "X-Mujaddid-Delivery": str(delivery.pk),
        SIGNATURE_HEADER: sign(endpoint.secret, int(time.time()), body),
    }
    status, error = None, ""
    try:
        validate_url(endpoint.url)
        status = _post(endpoint.url, body, headers)
    except WebhookConfigError as exc:
        error = str(exc)
        status = 0  # never retried: the target itself is unacceptable
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:255]

    delivery.attempts += 1
    delivery.response_status = status or None
    if status is not None and 200 <= status < 300:
        delivery.status, delivery.delivered_at, delivery.last_error = (
            WebhookDelivery.SUCCEEDED, timezone.now(), "")
    else:
        delivery.last_error = error or f"HTTP {status}"
        permanent = status == 0 or (status is not None and 400 <= status < 500 and status != 429)
        if permanent or delivery.attempts >= MAX_ATTEMPTS:
            delivery.status = WebhookDelivery.FAILED
        else:
            delivery.next_attempt_at = timezone.now() + timedelta(
                seconds=BACKOFF_SECONDS[delivery.attempts - 1])
    delivery.save()
    ActivityLogService.log(
        org_id=delivery.organization_id,
        action=(ActivityLog.Action.DELIVERED if delivery.status == WebhookDelivery.SUCCEEDED
                else ActivityLog.Action.FAILED),
        entity_type=ActivityLog.EntityType.WEBHOOK_DELIVERY, entity_id=delivery.pk,
        metadata={"event": delivery.event, "endpoint_id": endpoint.pk, "url": endpoint.url,
                  "attempt": delivery.attempts, "response_status": delivery.response_status,
                  "status": delivery.status, "error": delivery.last_error},
    )
    return delivery


def deliver_due(limit=100):
    """Retry every pending delivery whose time has come (cron / management command)."""
    due = WebhookDelivery.objects.select_related("endpoint").filter(
        status=WebhookDelivery.PENDING, next_attempt_at__lte=timezone.now()
    ).order_by("next_attempt_at")[:limit]
    results = {"attempted": 0, "succeeded": 0, "failed": 0}
    for delivery in due:
        attempt(delivery)
        results["attempted"] += 1
        if delivery.status == WebhookDelivery.SUCCEEDED:
            results["succeeded"] += 1
        elif delivery.status == WebhookDelivery.FAILED:
            results["failed"] += 1
    return results


# ── event helpers used by the billing / subscription services ────────────

def invoice_issued(invoice):
    emit(invoice.organization_id, "invoice.issued", {"invoice": serializers.invoice(invoice)})


def invoice_paid(invoice):
    emit(invoice.organization_id, "invoice.paid", {"invoice": serializers.invoice(invoice)})


def credit_note_issued(note):
    emit(note.organization_id, "credit_note.issued", {"credit_note": serializers.credit_note(note)})


def subscription_cancelled(sub):
    emit(sub.organization_id, "subscription.cancelled",
         {"subscription": serializers.subscription(sub)})


def subscription_created(sub):
    emit(sub.organization_id, "subscription.created",
         {"subscription": serializers.subscription(sub)})


def subscription_renewed(sub):
    emit(sub.organization_id, "subscription.renewed",
         {"subscription": serializers.subscription(sub)})


def payment_failed(attempt):
    """Online payment attempt failed; the invoice itself is untouched."""
    emit(attempt.organization_id, "payment.failed", {
        "payment_attempt": {
            "id": attempt.pk, "invoice_id": attempt.invoice_id, "provider": attempt.provider,
            "amount": f"{attempt.amount:.2f}", "currency": attempt.currency,
            "error": attempt.error,
        },
        "invoice": serializers.invoice(attempt.invoice),
    })
