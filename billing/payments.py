"""Online payments: provider abstraction, Moyasar implementation, and the services
that turn a verified provider event into a ledger ``Payment``.

All money rules live in ``billing.services.record_payment`` (no overpayment, status
derivation, activity log); this module only initiates attempts and validates events.
"""
import hashlib
import hmac
import json
import logging
import uuid
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from dataclasses import dataclass, field
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils.translation import gettext_noop

from activity.models import ActivityLog
from billing.audit import log_invoice, snapshot
from billing.models import Invoice, PaymentAttempt, WebhookEvent
from billing.services import PaymentError, record_payment

logger = logging.getLogger(__name__)
A = ActivityLog.Action


class PaymentsError(Exception):
    """Online payment cannot proceed (not configured, not payable, provider down)."""


class InvalidWebhook(Exception):
    """Signature missing/invalid or payload malformed -> HTTP 400."""


@dataclass
class WebhookData:
    event_id: str
    event_type: str
    status: str                 # "paid" | "failed" | "other"
    payment_id: str = ""
    provider_ref: str = ""
    amount_minor: int = 0
    currency: str = ""
    metadata: dict = field(default_factory=dict)
    message: str = ""


class PaymentProvider:
    name = ""

    def create_checkout(self, attempt, *, description, return_url, callback_url):
        """Return ``(provider_ref, hosted_url)``; raise PaymentsError on failure."""
        raise NotImplementedError

    def parse_webhook(self, headers, body):
        """Verify authenticity and return :class:`WebhookData`; raise InvalidWebhook."""
        raise NotImplementedError


def to_minor(amount):
    return int((Decimal(amount) * 100).to_integral_value())


@dataclass
class ChargeResult:
    status: str                 # "paid" | "failed" | "pending"
    payment_id: str = ""
    message: str = ""


class MoyasarProvider(PaymentProvider):
    name = "moyasar"

    def _post(self, path, payload):
        return self._request("POST", path, payload)

    def _request(self, method, path, payload=None):
        key = settings.MOYASAR_SECRET_KEY
        if not key:
            raise PaymentsError("provider not configured")
        req = urllib.request.Request(
            settings.MOYASAR_API_URL.rstrip("/") + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={
                "Authorization": "Basic " + b64encode(f"{key}:".encode()).decode(),
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 (fixed https API)
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except (urllib.error.URLError, ValueError, OSError) as exc:
            raise PaymentsError("provider request failed") from exc

    def fetch_token(self, token):
        """Verify a browser-created token server-side; returns display data only."""
        data = self._request("GET", "/tokens/" + urllib.parse.quote(str(token), safe=""))
        try:
            return {"brand": str(data.get("brand") or "")[:20], "last4": str(data["last_four"])[-4:],
                    "exp_month": int(data["month"]), "exp_year": int(data["year"])}
        except (KeyError, TypeError, ValueError) as exc:
            raise PaymentsError("provider returned an invalid token") from exc

    def delete_token(self, token):
        self._request("DELETE", "/tokens/" + urllib.parse.quote(str(token), safe=""))

    def fetch_payment(self, attempt):
        """Current provider status of a previously started charge (read-only)."""
        data = self._request("GET", "/payments/" + urllib.parse.quote(attempt.provider_ref, safe=""))
        source = data.get("source") if isinstance(data.get("source"), dict) else {}
        status = {"paid": "paid", "failed": "failed"}.get(str(data.get("status")), "pending")
        try:
            amount_ok = int(data.get("amount") or 0) == to_minor(attempt.amount)
        except (TypeError, ValueError):
            amount_ok = False
        if status == "paid" and (not amount_ok or str(data.get("currency", "")).upper() != attempt.currency):
            status = "failed"
        return ChargeResult(status, str(data.get("id") or attempt.provider_ref),
                            str(source.get("message") or data.get("message") or "")[:200])

    def charge_token(self, attempt, token, *, description, callback_url):
        """Charge a stored token. ``given_id`` makes provider-side retries idempotent."""
        data = self._post("/payments", {
            "given_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"mujaddid-attempt-{attempt.pk}")),
            "amount": to_minor(attempt.amount), "currency": attempt.currency,
            "description": description, "callback_url": callback_url,
            "source": {"type": "token", "token": token, "3ds": False},
            "metadata": {"attempt_id": str(attempt.pk), "org_id": str(attempt.organization_id),
                         "invoice_id": str(attempt.invoice_id)},
        })
        source = data.get("source") if isinstance(data.get("source"), dict) else {}
        status = {"paid": "paid", "failed": "failed"}.get(str(data.get("status")), "pending")
        try:
            amount_ok = int(data.get("amount") or 0) == to_minor(attempt.amount)
        except (TypeError, ValueError):
            amount_ok = False
        if status == "paid" and (not amount_ok or str(data.get("currency", "")).upper() != attempt.currency):
            status = "failed"
        return ChargeResult(status, str(data.get("id") or ""),
                            str(source.get("message") or data.get("message") or "")[:200])

    def refund(self, payment_id, amount, *, expected_total_minor):
        """Refund ``amount`` of a gateway payment. ``expected_total_minor`` is the cumulative
        refunded amount we expect the provider to report afterwards (earlier refunds + this one).
        Returns the provider payment id; raises PaymentsError when not confirmed."""
        data = self._post("/payments/" + urllib.parse.quote(str(payment_id), safe="") + "/refund",
                          {"amount": to_minor(amount)})
        try:
            refunded = int(data.get("refunded") or 0)
        except (TypeError, ValueError):
            refunded = 0
        if str(data.get("status")) not in ("refunded", "paid") or refunded < expected_total_minor:
            raise PaymentsError(str(data.get("message") or "refund not confirmed")[:200])
        return str(data.get("id") or payment_id)

    def create_checkout(self, attempt, *, description, return_url, callback_url):
        data = self._post("/invoices", {
            "amount": to_minor(attempt.amount),
            "currency": attempt.currency,
            "description": description,
            "callback_url": callback_url,
            "success_url": return_url,
            "back_url": return_url,
            "metadata": {"attempt_id": str(attempt.pk), "org_id": str(attempt.organization_id),
                         "invoice_id": str(attempt.invoice_id)},
        })
        ref, url = data.get("id"), data.get("url")
        if not ref or not url:
            raise PaymentsError("provider returned no checkout url")
        return str(ref), str(url)

    def parse_webhook(self, headers, body):
        expected = settings.MOYASAR_WEBHOOK_SECRET
        try:
            payload = json.loads(body.decode("utf-8"))
            token = str(payload.get("secret_token") or "")
            data = payload["data"]
            event_id, event_type = str(payload["id"]), str(payload.get("type", ""))
        except (ValueError, KeyError, AttributeError, UnicodeDecodeError, TypeError):
            raise InvalidWebhook("malformed payload")
        if not expected or not hmac.compare_digest(
            hashlib.sha256(token.encode()).digest(), hashlib.sha256(expected.encode()).digest()
        ):
            raise InvalidWebhook("bad signature")
        if not isinstance(data, dict):
            raise InvalidWebhook("malformed payload")
        status = {"payment_paid": "paid", "payment_failed": "failed"}.get(event_type, "other")
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        try:
            amount_minor = int(data.get("amount") or 0)
        except (TypeError, ValueError):
            raise InvalidWebhook("malformed payload")
        return WebhookData(
            event_id=event_id, event_type=event_type, status=status,
            payment_id=str(data.get("id") or ""), provider_ref=str(data.get("invoice_id") or ""),
            amount_minor=amount_minor, currency=str(data.get("currency") or "").upper(),
            metadata=meta, message=str(data.get("message") or "")[:200],
        )


PROVIDERS = {"moyasar": MoyasarProvider}


def get_provider():
    cls = PROVIDERS.get(settings.PAYMENTS_PROVIDER)
    if cls is None:
        raise PaymentsError("unknown payment provider")
    return cls()


def can_pay_online(invoice):
    return invoice.status in ("pending", "overdue", "partially_paid") and invoice.balance > 0


def initiate_payment(invoice, *, return_url, callback_url, provider=None):
    """Create a hosted checkout for the invoice's current balance; returns the attempt."""
    invoice = Invoice.objects.get(pk=invoice.pk)
    if not can_pay_online(invoice):
        raise PaymentsError(gettext_noop("This invoice cannot be paid online"))
    provider = provider or get_provider()
    attempt = PaymentAttempt.objects.create(
        organization=invoice.organization, invoice=invoice, provider=provider.name,
        amount=invoice.balance, currency=settings.PAYMENTS_CURRENCY,
    )
    try:
        ref, url = provider.create_checkout(
            attempt, description=f"{invoice.display_number}", return_url=return_url,
            callback_url=callback_url,
        )
    except PaymentsError as exc:
        _fail(attempt, str(exc), via="initiate")
        raise
    attempt.provider_ref, attempt.checkout_url = ref, url
    attempt.save(update_fields=["provider_ref", "checkout_url", "updated_at"])
    log_invoice(invoice, A.PAYMENT_INITIATED, None, attempt_id=attempt.pk, provider=provider.name,
                amount=str(attempt.amount), currency=attempt.currency, provider_ref=ref)
    return attempt


def _fail(attempt, reason, via="webhook"):
    attempt.status, attempt.error = "failed", reason[:255]
    attempt.save(update_fields=["status", "error", "updated_at"])
    log_invoice(attempt.invoice, A.PAYMENT_FAILED, None, attempt_id=attempt.pk,
                provider=attempt.provider, error=reason[:255], via=via,
                amount=str(attempt.amount), currency=attempt.currency)
    from api import webhooks
    webhooks.payment_failed(attempt)


def _reject(provider, event, reason, attempt=None):
    """Log a verified-but-unacceptable event (mismatch etc.) and tell the caller it is a 400."""
    org_id = attempt.organization_id if attempt else None
    if attempt is not None and attempt.status == "initiated":
        _fail(attempt, reason)
    WebhookEvent.objects.get_or_create(
        provider=provider, event_id=event.event_id,
        defaults={"event_type": event.event_type, "organization_id": org_id, "outcome": "rejected"},
    )
    logger.warning("Rejected %s webhook %s: %s", provider, event.event_id, reason)
    return "rejected"


def handle_webhook(provider, headers, body):
    """Process a provider webhook. Returns an outcome string; raises InvalidWebhook for 400.

    Outcomes: ``succeeded``, ``failed``, ``duplicate``, ``ignored``, ``rejected``
    (``rejected`` is also a 400 for the caller).
    """
    event = provider.parse_webhook(headers, body)  # signature check first
    if WebhookEvent.objects.filter(provider=provider.name, event_id=event.event_id).exists():
        return "duplicate"
    if event.status == "other":
        _store(provider.name, event, None, "ignored")
        return "ignored"

    attempt = _find_attempt(provider.name, event)
    if attempt is None:
        return _reject(provider.name, event, "unknown attempt")
    meta_org = str(event.metadata.get("org_id", ""))
    if meta_org and meta_org != str(attempt.organization_id):
        return _reject(provider.name, event, "organization mismatch", attempt)

    if event.status == "failed":
        with transaction.atomic():
            if not _store(provider.name, event, attempt.organization_id, "failed"):
                return "duplicate"
            if attempt.status == "initiated":
                _fail(attempt, event.message or "payment failed")
        return "failed"

    # paid
    if attempt.status == "succeeded":
        _store(provider.name, event, attempt.organization_id, "duplicate")
        return "duplicate"
    if event.currency != attempt.currency or event.amount_minor != to_minor(attempt.amount):
        return _reject(provider.name, event, "amount or currency mismatch", attempt)

    try:
        with transaction.atomic():
            if not _store(provider.name, event, attempt.organization_id, "succeeded"):
                return "duplicate"
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
            if attempt.status == "succeeded":
                return "duplicate"
            payment = record_payment(
                attempt.invoice, attempt.amount, method="card",
                reference=(event.payment_id or attempt.provider_ref)[:100],
                note=f"{provider.name} online payment",
            )
            attempt.status, attempt.payment, attempt.error = "succeeded", payment, ""
            attempt.save(update_fields=["status", "payment", "error", "updated_at"])
            log_invoice(payment.invoice, A.PAYMENT_SUCCEEDED, None, attempt_id=attempt.pk,
                        provider=provider.name, payment_id=payment.pk, amount=str(attempt.amount),
                        currency=attempt.currency, provider_event=event.event_id,
                        after=snapshot(payment.invoice))
    except PaymentError as exc:
        # e.g. balance dropped (credit note / manual payment) while the customer was paying:
        # nothing is recorded; the failure is logged and the event is kept for follow-up.
        attempt = PaymentAttempt.objects.get(pk=attempt.pk)
        _fail(attempt, str(exc))
        WebhookEvent.objects.get_or_create(
            provider=provider.name, event_id=event.event_id,
            defaults={"event_type": event.event_type, "organization_id": attempt.organization_id,
                      "outcome": "rejected"},
        )
        return "rejected"
    return "succeeded"


def _find_attempt(provider_name, event):
    qs = PaymentAttempt.objects.select_related("invoice__subscription__customer", "organization")
    qs = qs.filter(provider=provider_name)
    attempt_id = str(event.metadata.get("attempt_id", ""))
    if attempt_id.isdigit():
        attempt = qs.filter(pk=int(attempt_id)).first()
    elif event.provider_ref:
        attempt = qs.filter(provider_ref=event.provider_ref).first()
    else:
        return None
    if attempt and event.provider_ref and attempt.provider_ref and event.provider_ref != attempt.provider_ref:
        return None
    return attempt


def _store(provider_name, event, org_id, outcome):
    """Insert the event row; False when another worker already stored it (replay race)."""
    try:
        with transaction.atomic():
            WebhookEvent.objects.create(
                provider=provider_name, event_id=event.event_id, event_type=event.event_type,
                organization_id=org_id, outcome=outcome,
            )
    except IntegrityError:
        return False
    return True
