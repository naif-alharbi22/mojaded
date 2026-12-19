from uuid import UUID
import pytest
from django.test import RequestFactory, override_settings
from django.urls import reverse

from accounts import throttle
from activity.models import ActivityLog

pytestmark = pytest.mark.django_db


def _req(xff=None, remote="10.0.0.1"):
    meta = {"REMOTE_ADDR": remote}
    if xff:
        meta["HTTP_X_FORWARDED_FOR"] = xff
    return RequestFactory().get("/", **meta)


def test_xff_ignored_without_trusted_proxy():
    assert throttle.client_ip(_req("1.2.3.4")) == "10.0.0.1"


@override_settings(TRUSTED_PROXY_COUNT=1)
def test_xff_uses_trusted_hop_not_spoofed_left_entries():
    assert throttle.client_ip(_req("6.6.6.6, 1.2.3.4")) == "1.2.3.4"


@override_settings(TRUSTED_PROXY_COUNT=2)
def test_xff_too_short_or_invalid_falls_back():
    assert throttle.client_ip(_req("1.2.3.4")) == "10.0.0.1"
    assert throttle.client_ip(_req("junk, 1.2.3.4")) == "10.0.0.1"


def _post(client, plan, **over):
    data = {"name": plan.name, "amount": str(plan.amount), "billing_cycle": plan.billing_cycle,
            "trial_days": plan.trial_days, "description": ""}
    data.update(over)
    return client.post(reverse("subscriptions:edit_plan", args=[plan.id]), data)


def test_plan_price_edit_is_logged(owner_client, org_a, data_a):
    plan = data_a[1]
    _post(owner_client, plan, amount="25.00", billing_cycle="yearly")
    log = ActivityLog.objects.get(entity_type="plan", entity_id=plan.id)
    assert log.org_id == UUID(int=org_a.id) and log.user_id == org_a.owner_user.id
    assert log.metadata["changed_fields"] == {
        "amount": {"old": "10.00", "new": "25.00"},
        "billing_cycle": {"old": "monthly", "new": "yearly"},
    }


def test_plan_edit_without_price_change_not_logged(owner_client, data_a):
    _post(owner_client, data_a[1], name="renamed")
    assert not ActivityLog.objects.filter(entity_type="plan").exists()


def test_cross_tenant_plan_edit_not_logged(owner_client, data_b):
    _post(owner_client, data_b[1], amount="99.00")
    assert not ActivityLog.objects.filter(entity_type="plan").exists()
    data_b[1].refresh_from_db()
    assert str(data_b[1].amount) == "10.00"


def test_billing_icon_buttons_labelled(owner_client, data_a):
    html = owner_client.get(reverse("billing:billing")).content.decode()
    assert html.count("aria-label=") >= 2 and 'aria-hidden="true"' in html
