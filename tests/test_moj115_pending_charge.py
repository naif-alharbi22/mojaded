import pytest
from django.utils import timezone

from activity.models import ActivityLog
from billing import cards, payments
from billing.models import Payment, PaymentAttempt
from tests.test_moj109_cards import TOKEN_INFO, FakeProvider, _cust, _inv, cfg  # noqa: F401

pytestmark = pytest.mark.django_db


class PollProvider(FakeProvider):
    def __init__(self, polled="pending", **kw):
        super().__init__(**kw)
        self.polled, self.fetched = polled, []

    def fetch_payment(self, attempt):
        self.fetched.append(attempt.pk)
        if self.polled == "error":
            raise payments.PaymentsError("down")
        return payments.ChargeResult(self.polled, attempt.provider_ref, "declined")


def _pending(org):
    inv = _inv(org)
    cards.add_method(_cust(inv), "tok_1", provider=FakeProvider())
    prov = PollProvider(charge="pending")
    outcome, att = cards.charge_default_method(inv, provider=prov)
    assert outcome == "pending"
    return inv, att


def test_pending_blocks_second_charge(org_a):
    inv, att = _pending(org_a)
    prov = PollProvider(polled="pending")
    assert cards.charge_default_method(inv, provider=prov)[0] == "pending"
    assert prov.charges == [] and PaymentAttempt.objects.filter(invoice=inv).count() == 1


def test_provider_error_treated_as_pending(org_a):
    inv, _ = _pending(org_a)
    prov = PollProvider(polled="error")
    assert cards.charge_default_method(inv, provider=prov)[0] == "pending"
    assert prov.charges == []


def test_paid_reconciled_idempotently(org_a):
    inv, att = _pending(org_a)
    prov = PollProvider(polled="paid")
    assert cards.charge_default_method(inv, provider=prov)[0] == "paid"
    assert prov.charges == [] and Payment.objects.filter(invoice=inv).count() == 1
    att.refresh_from_db()
    assert att.status == "succeeded"
    cards.charge_default_method(inv, provider=prov)
    assert Payment.objects.filter(invoice=inv).count() == 1
    assert ActivityLog.objects.filter(org_id=org_a.pk, action=ActivityLog.Action.PAYMENT_SUCCEEDED).exists()


def test_failed_reconciled_then_new_charge(org_a):
    inv, att = _pending(org_a)
    prov = PollProvider(polled="failed", charge="paid")
    assert cards.charge_default_method(inv, provider=prov)[0] == "paid"
    att.refresh_from_db()
    assert att.status == "failed" and len(prov.charges) == 1
    assert ActivityLog.objects.filter(org_id=org_a.pk, action=ActivityLog.Action.PAYMENT_FAILED).exists()


def test_reconcile_tenant_isolated(org_a, org_b):
    inv_a, att_a = _pending(org_a)
    inv_b = _inv(org_b)
    cards.add_method(_cust(inv_b), "tok_b", provider=FakeProvider())
    prov = PollProvider(polled="pending", charge="paid")
    assert cards.charge_default_method(inv_b, provider=prov)[0] == "paid"
    assert att_a.pk not in prov.fetched
