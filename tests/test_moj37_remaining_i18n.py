import re
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import PasswordResetCode
from tests.conftest import make_data, make_member, make_org

AR = re.compile(r"[\u0600-\u06FF]")
SWITCHER = "العربيّة"


def _visible(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S)
    return html.replace(SWITCHER, "")


@pytest.fixture
def owner_client(client, db):
    org, owner = make_org("i18n37")
    make_data(org, "i18n37")
    client.force_login(owner)
    return client


def _set_lang(client, lang):
    client.cookies.load({"django_language": lang})


def _check(client, url, ar_snippet, en_snippet, status=200):
    _set_lang(client, "en")
    r = client.get(url)
    assert r.status_code == status
    html = r.content.decode()
    assert 'dir="ltr"' in html or "<html" not in html
    assert en_snippet in html
    assert not AR.search(_visible(html)), AR.findall(_visible(html))[:10]
    _set_lang(client, "ar")
    html = client.get(url).content.decode()
    assert ar_snippet in html
    assert 'dir="rtl"' in html or "<html" not in html


@pytest.mark.parametrize("url,ar,en", [
    ("/", "إدارة الاشتراكات", "Everything you need in one place"),
    ("/forgot-password/", "إرسال رمز التحقق", "Send verification code"),
    ("/subscriptions/account-inactive/", "حسابك غير مفعّل", "Your account is not active"),
])
def test_public_pages(client, db, url, ar, en):
    _check(client, url, ar, en)


@pytest.mark.parametrize("url,ar,en", [
    ("/subscriptions/plans/", "إضافة باقة جديدة", "Add new plan"),
    ("/subscriptions/plans/new/", "اسم الباقة", "Plan name"),
    ("/billing/", "إضافة فاتورة جديدة", "Add new invoice"),
    ("/billing/new/", "نوع الفاتورة", "Invoice type"),
])
def test_plans_and_billing(owner_client, url, ar, en):
    _check(owner_client, url, ar, en)


def test_billing_row_actions_and_credit_modal(owner_client):
    from billing.models import Invoice

    inv = Invoice.objects.first()
    _check(owner_client, f"/billing/credit/{inv.id}/", "السبب", "Reason")
    _check(owner_client, "/billing/", "تسجيل كمدفوعة", "Mark as paid")


def test_plans_edit_and_empty_state_english(owner_client):
    from subscriptions.models import Plan

    plan = Plan.objects.first()
    _check(owner_client, f"/subscriptions/plans/edit/{plan.id}/", "تحديث", "Update")


def test_verify_and_reset_pages(client, db):
    org, owner = make_org("i18n37b")
    code = PasswordResetCode.objects.create(
        user=owner, code_hash="x", expires_at=timezone.now() + timedelta(minutes=10)
    )
    session = client.session
    session["password_reset_email"] = owner.email
    session["password_reset_code_id"] = code.id
    session.save()
    _check(client, "/verify-code/", "أدخل رمز التحقق", "Enter verification code")
    _check(client, "/reset-password/", "حفظ كلمة المرور", "Save password")


def test_access_denied_both_languages(client, db):
    org, _ = make_org("i18n37c")
    viewer = make_member(org, "viewer", "viewer37")
    client.force_login(viewer)
    _set_lang(client, "en")
    html = client.get("/billing/new/", follow=True).content.decode()
    assert "No permission" in html and not AR.search(_visible(html))
    _set_lang(client, "ar")
    html = client.get("/billing/new/", follow=True).content.decode()
    assert "لا توجد صلاحية" in html


def test_mark_paid_toast_english(owner_client):
    from billing.models import Invoice

    inv = Invoice.objects.first()
    _set_lang(owner_client, "en")
    r = owner_client.post(f"/billing/mark-paid/{inv.id}/")
    assert not AR.search(r.content.decode() + str(r.headers))
