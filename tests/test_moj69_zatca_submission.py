from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import Invoice, ZatcaSubmission
from billing.services import create_credit_note, record_issued
from billing.zatca_submit import (
    MAX_ATTEMPTS, ZatcaClient, ZatcaNetworkError, ZatcaResult, attempt_submission,
    process_due, retry_submission,
)

from .conftest import make_data

pytestmark = pytest.mark.django_db


class FakeClient(ZatcaClient):
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def submit(self, document):
        self.calls.append(document)
        o = self.outcomes.pop(0)
        if isinstance(o, Exception):
            raise o
        return o


OK = ZatcaResult(accepted=True, http_status=200)
BAD = ZatcaResult(accepted=False, http_status=400, messages=["BR-KSA-12 invalid"])


def _issued(org, tag="a"):
    _c, _p, _s, inv = make_data(org, tag)
    record_issued(inv)
    return inv


def _logs(org, inv):
    return ActivityLog.objects.filter(org_id=org.pk, action="zatca_submitted", entity_id=inv.pk)


def test_issue_queues_pending_submission(org_a):
    inv = _issued(org_a)
    sub = inv.zatca_document.submission
    assert sub.status == "pending" and sub.attempts == 0 and sub.organization_id == org_a.pk


def test_simplified_invoice_is_reported(org_a):
    inv = _issued(org_a)
    sub = attempt_submission(inv.zatca_document.submission, client=FakeClient(OK))
    assert sub.status == "reported" and sub.completed_at and sub.attempts == 1


def test_standard_invoice_is_cleared(org_a):
    from django.db import connection
    inv = _issued(org_a)
    # force standard classification via raw SQL (documents are immutable through the ORM)
    with connection.cursor() as cur:
        cur.execute("UPDATE billing_zatcadocument SET is_standard = true WHERE id = %s", [inv.zatca_document.pk])
    sub = attempt_submission(ZatcaSubmission.objects.get(document__invoice=inv), client=FakeClient(OK))
    assert sub.status == "cleared"


def test_rejection_stores_errors_and_can_retry(org_a):
    inv = _issued(org_a)
    sub = attempt_submission(inv.zatca_document.submission, client=FakeClient(BAD))
    assert sub.status == "rejected" and "BR-KSA-12" in sub.last_error and sub.messages == ["BR-KSA-12 invalid"]
    sub = retry_submission(sub, client=FakeClient(OK))
    assert sub.status == "reported" and sub.attempts == 1
    assert _logs(org_a, inv).count() == 2


def test_network_failure_backoff_then_retry(org_a):
    inv = _issued(org_a)
    sub = inv.zatca_document.submission
    before = timezone.now()
    sub = attempt_submission(sub, client=FakeClient(ZatcaNetworkError("timeout")))
    assert sub.status == "pending" and sub.attempts == 1 and "timeout" in sub.last_error
    assert sub.next_attempt_at >= before + timedelta(seconds=59)
    # not due yet -> process_due skips it
    c = FakeClient(OK)
    assert process_due(client=c)["attempted"] == 0
    # due -> retried automatically
    assert process_due(client=c, now=sub.next_attempt_at + timedelta(seconds=1))["attempted"] == 1
    sub.refresh_from_db()
    assert sub.status == "reported" and sub.attempts == 2
    assert _logs(org_a, inv).count() == 2


def test_attempts_exhausted_stop_scheduling(org_a):
    inv = _issued(org_a)
    sub = inv.zatca_document.submission
    c = FakeClient(*[ZatcaNetworkError("down")] * MAX_ATTEMPTS)
    for _ in range(MAX_ATTEMPTS):
        sub = attempt_submission(sub, client=c)
    assert sub.status == "pending" and sub.next_attempt_at is None
    sub = retry_submission(sub, client=FakeClient(OK))
    assert sub.status == "reported"


def test_activity_log_entry_per_attempt(org_a):
    inv = _issued(org_a)
    sub = attempt_submission(inv.zatca_document.submission, client=FakeClient(ZatcaNetworkError("x")))
    attempt_submission(sub, client=FakeClient(OK), user=org_a.owner_user)
    fail, ok = _logs(org_a, inv).order_by("created_at")
    assert fail.metadata["outcome"] == "network_error" and fail.org_id.int == org_a.pk
    assert ok.metadata["outcome"] == "accepted" and ok.user_id == org_a.owner_user.pk
    assert ok.metadata["before"] == {"zatca_status": "pending"}
    assert ok.metadata["after"] == {"zatca_status": "reported"}


def test_invoice_unchanged_by_failed_submission(org_a):
    inv = _issued(org_a)
    snap = Invoice.objects.filter(pk=inv.pk).values().get()
    xml = inv.zatca_document.xml
    attempt_submission(inv.zatca_document.submission, client=FakeClient(BAD))
    assert Invoice.objects.filter(pk=inv.pk).values().get() == snap
    inv.zatca_document.refresh_from_db()
    assert inv.zatca_document.xml == xml


def test_credit_note_gets_own_submission(org_a):
    inv = _issued(org_a)
    note = create_credit_note(inv, amount=Decimal("5.00"), reason="r")
    sub = note.zatca_document.submission
    assert sub.status == "pending" and sub.document_id != inv.zatca_document.pk
    attempt_submission(sub, client=FakeClient(OK))
    log = ActivityLog.objects.get(org_id=org_a.pk, action="zatca_submitted", entity_type="credit_note")
    assert log.entity_id.int == note.pk and log.metadata["document_type"] == "credit_note"


def test_no_client_configured_keeps_pending(org_a, settings):
    settings.ZATCA_API_BASE = settings.ZATCA_CSID = settings.ZATCA_SECRET = ""
    inv = _issued(org_a)
    sub = attempt_submission(inv.zatca_document.submission)
    assert sub.attempts == 0 and sub.status == "pending"


def test_tenant_isolation(org_a, org_b, client):
    inv_a = _issued(org_a, "a")
    inv_b = _issued(org_b, "b")
    sub_b = inv_b.zatca_document.submission
    assert ZatcaSubmission.objects.for_org(org_a).count() == 1
    client.force_login(org_a.owner_user)
    # org A cannot retry org B's submission
    client.post(reverse("billing:zatca_retry", args=[sub_b.pk]))
    sub_b.refresh_from_db()
    assert sub_b.attempts == 0
    # org A cannot see org B's invoice detail; own detail shows badge
    assert client.get(reverse("billing:invoice_detail", args=[inv_b.pk])).status_code == 404
    page = client.get(reverse("billing:invoice_detail", args=[inv_a.pk])).content.decode()
    assert 'data-zatca-status="pending"' in page


def test_retry_view_runs_attempt(org_a, client, settings, monkeypatch):
    settings.ZATCA_API_BASE, settings.ZATCA_CSID, settings.ZATCA_SECRET = "https://x", "a", "b"
    inv = _issued(org_a)
    fake = FakeClient(OK)
    monkeypatch.setattr("billing.zatca_submit.get_client", lambda: fake)
    client.force_login(org_a.owner_user)
    r = client.post(reverse("billing:zatca_retry", args=[inv.zatca_document.submission.pk]))
    assert r.status_code == 200
    assert ZatcaSubmission.objects.get(document__invoice=inv).status == "reported"
