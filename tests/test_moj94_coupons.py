from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing.models import Invoice
from billing.services import create_credit_note, create_invoice
from common.testing import active_status, make_org, make_subscription
from subscriptions import services
from subscriptions.models import Coupon, CouponDeleteError, Plan

pytestmark = pytest.mark.django_db
D = Decimal


def _sub(org, price="100.00"):
    sub = make_subscription(org, status=active_status())
    sub.plan.amount = D(price)
    sub.plan.save()
    sub.price_version = sub.plan.current_price  # price edit is grandfathered otherwise
    sub.next_billing_date = date(2026, 2, 1)
    sub.save()
    return sub


def _coupon(org, owner=None, **kw):
    kw.setdefault("code", "SAVE")
    kw.setdefault("discount_type", "percent")
    kw.setdefault("value", D("10"))
    return services.create_coupon(org, user=owner, **kw)


def test_percent_discount_vat_on_discounted_net():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner)
    services.apply_coupon(sub, "save", user=owner)
    inv = create_invoice(sub, owner)
    assert inv.discount_amount == D("10.00") and inv.coupon_code == "SAVE"
    assert inv.subtotal == D("90.00")
    assert inv.tax_amount == D("13.50") and inv.amount == D("103.50")  # 15% of 90


def test_fixed_discount_capped_at_line_amount():
    org, owner = make_org()
    sub = _sub(org, "50.00")
    _coupon(org, owner, discount_type="fixed", value=D("80"))
    services.apply_coupon(sub, "SAVE")
    inv = create_invoice(sub)
    assert inv.discount_amount == D("50.00") and inv.amount == D("0.00")


def test_100_percent_discount_marks_paid_and_advances():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner, value=D("100"), duration="forever")
    services.apply_coupon(sub, "SAVE")
    inv = create_invoice(sub, owner)
    sub.refresh_from_db()
    assert inv.amount == D("0.00") and inv.tax_amount == D("0.00")
    assert inv.status == "paid" and inv.balance == D("0.00")
    assert sub.next_billing_date == date(2026, 3, 1)


def test_rounding_half_up_two_places():
    org, owner = make_org()
    sub = _sub(org, "33.33")
    _coupon(org, owner, value=D("12.5"))
    services.apply_coupon(sub, "SAVE")
    inv = create_invoice(sub)
    assert inv.discount_amount == D("4.17")      # 4.16625
    assert inv.subtotal == D("29.16")
    assert inv.tax_amount == D("4.37")           # 4.374
    assert inv.amount == inv.subtotal + inv.tax_amount == D("33.53")


def test_once_applies_one_invoice_then_detaches():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner)
    services.apply_coupon(sub, "SAVE")
    first = create_invoice(sub)
    sub.refresh_from_db()
    second = create_invoice(sub)
    assert first.discount_amount == D("10.00") and second.discount_amount == 0
    assert sub.coupon_id is None


def test_repeating_n_cycles_and_forever():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner, duration="repeating", duration_cycles=3)
    services.apply_coupon(sub, "SAVE")
    amounts = []
    for _ in range(4):
        sub.refresh_from_db()
        amounts.append(create_invoice(sub).discount_amount)
    assert amounts == [D("10.00")] * 3 + [D("0")]

    sub2 = _sub(org)
    _coupon(org, owner, code="FOREVER", duration="forever")
    services.apply_coupon(sub2, "forever")
    for _ in range(5):
        sub2.refresh_from_db()
        assert create_invoice(sub2).discount_amount == D("10.00")
    assert sub2.coupon_id is not None


def test_issued_invoice_unchanged_by_later_coupon_changes():
    org, owner = make_org()
    sub = _sub(org)
    c = _coupon(org, owner)
    services.apply_coupon(sub, "SAVE")
    inv = create_invoice(sub)
    services.deactivate_coupon(c)
    inv.refresh_from_db()
    assert inv.discount_amount == D("10.00") and inv.amount == D("103.50")


def test_credit_note_never_exceeds_charged_amount():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner)
    services.apply_coupon(sub, "SAVE")
    inv = create_invoice(sub)
    with pytest.raises(Exception):
        create_credit_note(inv, reason="x", amount=D("115.00"))  # undiscounted total
    note = create_credit_note(inv, reason="refund", amount=D("103.50"))
    assert note.amount == D("103.50") and note.tax_amount == D("13.50")
    assert inv.remaining_amount == 0


def test_validation_errors():
    org, owner = make_org()
    sub = _sub(org)
    _coupon(org, owner, code="OLD", valid_until=timezone.localdate() - timedelta(days=1))
    _coupon(org, owner, code="FULL", max_redemptions=1)
    _coupon(org, owner, code="OFF")
    services.deactivate_coupon(Coupon.objects.get(code="OFF"), user=owner)
    for code, msg in [("OLD", "expired"), ("OFF", "not active"), ("NOPE", "Invalid")]:
        with pytest.raises(services.CouponError, match=msg):
            services.apply_coupon(sub, code)
    services.apply_coupon(sub, "FULL")
    other = _sub(org)
    with pytest.raises(services.CouponError, match="limit"):
        services.apply_coupon(other, "FULL")


@pytest.mark.parametrize("kw", [
    dict(value=D("0")), dict(value=D("101")), dict(value=D("-5")),
    dict(duration="repeating"), dict(duration="weird"), dict(discount_type="x"),
    dict(valid_from=date(2026, 5, 1), valid_until=date(2026, 4, 1)),
])
def test_create_coupon_rejects_invalid(kw):
    org, _ = make_org()
    with pytest.raises(services.CouponError):
        _coupon(org, **kw)


def test_duplicate_code_and_no_hard_delete():
    org, owner = make_org()
    c = _coupon(org, owner)
    with pytest.raises(services.CouponError):
        _coupon(org, owner, code="save")
    with pytest.raises(CouponDeleteError):
        c.delete()
    with pytest.raises(CouponDeleteError):
        Coupon.objects.all().delete()


def test_remove_coupon_and_activity_log():
    org, owner = make_org()
    sub = _sub(org)
    c = _coupon(org, owner)
    services.apply_coupon(sub, "SAVE", user=owner)
    inv = create_invoice(sub, owner)
    services.deactivate_coupon(c, user=owner)
    logs = ActivityLog.objects.filter(entity_type="coupon", entity_id=c.pk)
    assert set(logs.values_list("action", flat=True)) >= {
        "created", "applied", "redeemed", "deactivated"}
    created = logs.get(action="created")
    assert created.user == owner and created.org_id.int == org.id
    assert created.metadata["after"]["code"] == "SAVE"
    dea = logs.get(action="deactivated")
    assert dea.metadata["before"]["is_active"] is True and dea.metadata["after"]["is_active"] is False
    inv_log = ActivityLog.objects.get(entity_type="invoice", action="created",
                                      metadata__invoice_number=inv.display_number)
    assert inv_log.metadata["after"]["discount_amount"] == "10.00"
    assert inv_log.metadata["after"]["coupon_code"] == "SAVE"

    sub2 = _sub(org)
    _coupon(org, owner, code="TWO", duration="forever")
    services.apply_coupon(sub2, "TWO", user=owner)
    services.remove_coupon(sub2, user=owner)
    sub2.refresh_from_db()
    assert sub2.coupon_id is None
    assert create_invoice(sub2).discount_amount == 0
    with pytest.raises(services.CouponError):
        services.remove_coupon(sub2)


# ── tenant isolation & views ──
def _login(owner):
    c = Client()
    c.force_login(owner)
    return c


def test_cross_tenant_apply_rejected():
    a, owner_a = make_org("a")
    b, owner_b = make_org("b")
    _coupon(b, owner_b, code="BONLY")
    sub = _sub(a)
    with pytest.raises(services.CouponError):
        services.apply_coupon(sub, "BONLY")


def test_coupon_list_and_actions_tenant_scoped():
    a, owner_a = make_org("a")
    b, owner_b = make_org("b")
    ca = _coupon(a, owner_a, code="ACODE")
    cb = _coupon(b, owner_b, code="BCODE")
    sub_b = _sub(b)
    client = _login(owner_a)
    html = client.get(reverse("subscriptions:coupons")).content.decode()
    assert "ACODE" in html and "BCODE" not in html
    client.post(reverse("subscriptions:deactivate_coupon", args=[cb.id]))
    cb.refresh_from_db()
    assert cb.is_active
    # applying to another org's subscription is refused
    client.post(reverse("subscriptions:apply_coupon", args=[sub_b.id]), {"code": "ACODE"})
    sub_b.refresh_from_db()
    assert sub_b.coupon_id is None
    client.post(reverse("subscriptions:deactivate_coupon", args=[ca.id]))
    ca.refresh_from_db()
    assert not ca.is_active


def test_create_coupon_view_and_validation_message_arabic():
    a, owner = make_org("a")
    client = _login(owner)
    r = client.post(reverse("subscriptions:new_coupon"), {
        "code": "new1", "discount_type": "percent", "value": "15", "duration": "forever"})
    assert r.status_code == 200 and Coupon.objects.filter(organization=a, code="NEW1").exists()
    r = client.post(reverse("subscriptions:new_coupon"), {
        "code": "bad", "discount_type": "percent", "value": "150", "duration": "once"},
        HTTP_ACCEPT_LANGUAGE="ar")
    assert not Coupon.objects.filter(code="BAD").exists()
    from django.utils import translation
    with translation.override("ar"):
        from django.utils.translation import gettext
        assert gettext("Coupon has expired") != "Coupon has expired"


def test_rbac_viewer_cannot_create(db):
    from accounts.models import Role, User
    a, owner = make_org("a")
    Role.ensure_system_roles(a)
    viewer = User.objects.create_user("v", password="x")
    viewer.organization = a
    viewer.role = Role.objects.get(organization=a, slug="viewer")
    viewer.save()
    client = _login(viewer)
    assert client.get(reverse("subscriptions:coupons")).status_code == 200
    client.post(reverse("subscriptions:new_coupon"), {
        "code": "x", "discount_type": "percent", "value": "5", "duration": "once"})
    assert not Coupon.objects.filter(code="X").exists()
