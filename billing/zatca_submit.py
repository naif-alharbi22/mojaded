"""ZATCA Phase 2 submission: provider interface, sandbox client, status tracking and retries.

Reporting (simplified invoices) and clearance (standard invoices) go through a
`ZatcaClient`. Credentials come from the environment (ZATCA_API_BASE, ZATCA_CSID,
ZATCA_SECRET), never from the repository. Submission state lives on ZatcaSubmission;
the invoice, credit note and ZatcaDocument are never modified.
"""
import base64
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing.models import ZatcaDocument, ZatcaSubmission

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 60  # 1m, 2m, 4m, 8m, 16m between attempts


class ZatcaNetworkError(Exception):
    """Transient failure (timeout, connection, 5xx): safe to retry later."""


@dataclass
class ZatcaResult:
    accepted: bool
    http_status: int | None = None
    messages: list = field(default_factory=list)  # ZATCA warnings or error messages


class ZatcaClient:
    """Provider interface. `submit` returns a ZatcaResult or raises ZatcaNetworkError."""

    def submit(self, document: ZatcaDocument) -> ZatcaResult:  # pragma: no cover - interface
        raise NotImplementedError


class SandboxZatcaClient(ZatcaClient):
    """Calls the ZATCA developer-portal/sandbox compliance-style API with Basic auth."""

    def __init__(self, base_url, csid, secret, timeout=20):
        self.base_url, self.csid, self.secret, self.timeout = base_url.rstrip("/"), csid, secret, timeout

    def submit(self, document):
        path = "/invoices/clearance/single" if document.is_standard else "/invoices/reporting/single"
        body = json.dumps({
            "invoiceHash": document.document_hash,
            "uuid": str(document.uuid),
            "invoice": base64.b64encode(document.xml.encode()).decode(),
        }).encode()
        token = base64.b64encode(f"{self.csid}:{self.secret}".encode()).decode()
        req = urllib.request.Request(self.base_url + path, data=body, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "Accept-Version": "V2", "Accept-Language": "en",
            "Clearance-Status": "1" if document.is_standard else "0",
            "Authorization": f"Basic {token}",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (configured https API)
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ZatcaNetworkError(str(exc)) from exc
        if status >= 500 or status == 429:
            raise ZatcaNetworkError(f"ZATCA HTTP {status}")
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        validation = data.get("validationResults") or {}
        msgs = [m.get("message", "") for key in ("errorMessages", "warningMessages")
                for m in validation.get(key, [])]
        if not msgs and data.get("message"):
            msgs = [str(data["message"])]
        return ZatcaResult(accepted=200 <= status < 300, http_status=status, messages=msgs)


def get_client():
    """Configured client, or None when sandbox credentials are not set (submissions stay pending)."""
    base = getattr(settings, "ZATCA_API_BASE", "")
    csid, secret = getattr(settings, "ZATCA_CSID", ""), getattr(settings, "ZATCA_SECRET", "")
    if not (base and csid and secret):
        return None
    return SandboxZatcaClient(base, csid, secret)


def queue_submission(document):
    """Idempotently create the pending submission for a ZatcaDocument."""
    sub, _ = ZatcaSubmission.objects.get_or_create(
        document=document, defaults={"organization_id": document.organization_id,
                                     "next_attempt_at": timezone.now()})
    return sub


def _source(document):
    return document.invoice if document.invoice_id else document.credit_note


def _log_attempt(sub, before, outcome, user, error=""):
    doc = sub.document
    is_cn = bool(doc.credit_note_id)
    src = _source(doc)
    meta = {
        "outcome": outcome, "attempt": sub.attempts, "error": error,
        "messages": sub.messages, "http_status": sub.http_status,
        "document_type": "credit_note" if is_cn else "invoice",
        "document_number": src.display_number, "icv": doc.icv,
        "before": {"zatca_status": before}, "after": {"zatca_status": sub.status},
    }
    if is_cn:
        meta["credit_note_number"] = src.display_number
    ActivityLogService.log(
        org_id=doc.organization_id, action=ActivityLog.Action.ZATCA_SUBMITTED,
        entity_type=ActivityLog.EntityType.CREDIT_NOTE if is_cn else ActivityLog.EntityType.INVOICE,
        entity_id=src.pk, user=user, metadata=meta)


def attempt_submission(sub, client=None, user=None):
    """Make one submission attempt. Never raises for ZATCA/network failures."""
    client = client or get_client()
    if client is None:
        return sub
    with transaction.atomic():
        sub = ZatcaSubmission.objects.select_for_update().select_related("document").get(pk=sub.pk)
        if sub.status != ZatcaSubmission.PENDING:
            return sub
        before, now = sub.status, timezone.now()
        sub.attempts += 1
        sub.last_attempt_at = now
        outcome, error = "", ""
        try:
            result = client.submit(sub.document)
        except ZatcaNetworkError as exc:
            result, outcome, error = None, "network_error", str(exc)
        except Exception as exc:  # provider bug: treat as retryable, never break the caller
            logger.exception("ZATCA client crashed")
            result, outcome, error = None, "error", str(exc)
        if result is None:
            sub.last_error, sub.http_status = error, None
            exhausted = sub.attempts >= MAX_ATTEMPTS
            sub.next_attempt_at = None if exhausted else now + timedelta(
                seconds=BACKOFF_BASE_SECONDS * 2 ** (sub.attempts - 1))
        else:
            sub.http_status, sub.messages = result.http_status, result.messages
            sub.next_attempt_at = None
            if result.accepted:
                sub.status = ZatcaSubmission.CLEARED if sub.document.is_standard else ZatcaSubmission.REPORTED
                sub.last_error, sub.completed_at, outcome = "", now, "accepted"
            else:
                sub.status, outcome = ZatcaSubmission.REJECTED, "rejected"
                sub.last_error = "; ".join(result.messages)[:2000]
        sub.save()
        _log_attempt(sub, before, outcome, user, error=sub.last_error)
    return sub


def retry_submission(sub, client=None, user=None):
    """Manual retry: re-open a rejected or exhausted submission and attempt once."""
    if sub.status in (ZatcaSubmission.REPORTED, ZatcaSubmission.CLEARED):
        return sub
    sub.status, sub.next_attempt_at, sub.attempts = ZatcaSubmission.PENDING, timezone.now(), 0
    sub.save(update_fields=["status", "next_attempt_at", "attempts"])
    return attempt_submission(sub, client=client, user=user)


def process_due(client=None, now=None):
    """Queue missing submissions and attempt every due pending one. Returns counts."""
    now = now or timezone.now()
    for doc in ZatcaDocument.objects.filter(submission__isnull=True):
        queue_submission(doc)
    done = 0
    due = ZatcaSubmission.objects.filter(
        status=ZatcaSubmission.PENDING, next_attempt_at__isnull=False, next_attempt_at__lte=now)
    for sub in due:
        attempt_submission(sub, client=client)
        done += 1
    return {"attempted": done}
