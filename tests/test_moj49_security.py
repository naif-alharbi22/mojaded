import time
import uuid

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse

from accounts import twofactor
from accounts.models import RecoveryCode, TwoFactorDevice, UserSession
from activity.models import ActivityLog

from .conftest import make_member

PW = "correct-horse-battery"


def _enable(user):
    """Enroll fully; returns (secret, recovery_codes)."""
    secret = twofactor.begin_enrollment(user)
    codes = twofactor.confirm_enrollment(user, twofactor.totp_now(secret))
    assert codes
    return secret, codes


def _events(org, event=None):
    qs = ActivityLog.objects.filter(org_id=uuid.UUID(int=org.pk), action="security")
    if event:
        qs = [e for e in qs if e.metadata.get("event") == event]
    return list(qs)


@pytest.fixture
def owner(org_a):
    u = org_a.owner_user
    u.set_password(PW)
    u.save()
    return u


def _login_step1(client, user):
    return client.post(reverse("login"), {"username": user.username, "password": PW})


def test_totp_rfc6238_vector():
    # RFC 6238 SHA1 test vector, T=59 -> 94287082 (8 digits); last 6 = 287082
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert twofactor.totp_now(secret, at=59) == "287082"


def test_secret_stored_encrypted(owner):
    secret = twofactor.begin_enrollment(owner)
    assert secret not in TwoFactorDevice.objects.get(user=owner).secret_encrypted


def test_login_without_2fa_unchanged(client, owner):
    r = _login_step1(client, owner)
    assert r.url == reverse("dashboard:dashboard")
    assert "_auth_user_id" in client.session


def test_login_with_2fa_requires_code(client, owner):
    secret, _ = _enable(owner)
    r = _login_step1(client, owner)
    assert r.url == reverse("two_factor_challenge")
    assert "_auth_user_id" not in client.session
    assert client.get(reverse("dashboard:dashboard")).status_code == 302
    bad = client.post(reverse("two_factor_challenge"), {"code": "000000"})
    assert bad.status_code == 200 and "_auth_user_id" not in client.session
    # step already consumed during enrollment; use the next step
    code = twofactor.totp_now(secret, at=time.time() + 30)
    ok = client.post(reverse("two_factor_challenge"), {"code": code})
    assert ok.status_code == 302
    assert "_auth_user_id" in client.session
    assert _events(owner.organization, "2fa_challenge_failed")


def test_totp_replay_rejected(client, owner):
    secret, _ = _enable(owner)
    code = twofactor.totp_now(secret, at=time.time() + 30)
    _login_step1(client, owner)
    assert client.post(reverse("two_factor_challenge"), {"code": code}).status_code == 302
    c2 = Client()
    _login_step1(c2, owner)
    assert c2.post(reverse("two_factor_challenge"), {"code": code}).status_code == 200


def test_recovery_code_works_once(client, owner):
    _, codes = _enable(owner)
    _login_step1(client, owner)
    assert client.post(reverse("two_factor_challenge"), {"code": codes[0]}).status_code == 302
    c2 = Client()
    _login_step1(c2, owner)
    assert c2.post(reverse("two_factor_challenge"), {"code": codes[0]}).status_code == 200
    assert "_auth_user_id" not in c2.session
    assert _events(owner.organization, "2fa_recovery_code_used")
    assert RecoveryCode.objects.filter(user=owner).count() == 8
    assert all(len(c) == 11 for c in codes)
    assert codes[0] not in RecoveryCode.objects.filter(user=owner).values_list("code_hash", flat=True)


def test_challenge_throttled(client, owner):
    _enable(owner)
    _login_step1(client, owner)
    for _ in range(5):
        assert client.post(reverse("two_factor_challenge"), {"code": "111111"}).status_code == 200
    r = client.post(reverse("two_factor_challenge"), {"code": "111111"})
    assert r.status_code == 429


def test_challenge_without_pending_login_redirects(client):
    assert client.get(reverse("two_factor_challenge")).status_code == 302


def test_enroll_confirm_requires_valid_code(client, owner):
    client.force_login(owner)
    client.post(reverse("security_2fa_start"))
    client.post(reverse("security_2fa_confirm"), {"code": "123456"})
    assert not twofactor.has_2fa(owner)
    secret = twofactor.pending_secret(owner)
    r = client.post(reverse("security_2fa_confirm"), {"code": twofactor.totp_now(secret)})
    assert r.status_code == 200 and len(r.context["recovery_codes"]) == 8
    assert twofactor.has_2fa(owner)
    assert _events(owner.organization, "2fa_enabled")


def test_security_page_renders_qr(client, owner):
    client.force_login(owner)
    client.post(reverse("security_2fa_start"))
    r = client.get(reverse("security"))
    assert b"<svg" in r.content


def test_disable_needs_password_and_code(client, owner):
    secret, codes = _enable(owner)
    client.force_login(owner)
    client.post(reverse("security_2fa_disable"), {"password": "wrong", "code": codes[0]})
    assert twofactor.has_2fa(owner)
    client.post(reverse("security_2fa_disable"), {"password": PW, "code": "000000"})
    assert twofactor.has_2fa(owner)
    client.post(reverse("security_2fa_disable"), {"password": PW, "code": codes[1]})
    assert not twofactor.has_2fa(owner)
    assert _events(owner.organization, "2fa_disabled")


def test_session_revoke_logs_out_and_logged(owner):
    c1, c2 = Client(), Client()
    c1.force_login(owner)
    c2.force_login(owner)
    c1.get(reverse("security"))
    c2.get(reverse("security"))
    other = UserSession.objects.get(session_key=c2.session.session_key)
    r = c1.post(reverse("security_session_revoke", args=[other.pk]))
    assert r.status_code == 302
    assert c2.get(reverse("dashboard:dashboard")).status_code == 302  # to login
    assert not Session.objects.filter(session_key=other.session_key).exists()
    assert _events(owner.organization, "session_revoked")


def test_revoke_other_sessions(owner):
    c1, c2 = Client(), Client()
    c1.force_login(owner)
    c2.force_login(owner)
    c1.get(reverse("security"))
    c2.get(reverse("security"))
    c1.post(reverse("security_sessions_revoke_others"))
    assert c1.get(reverse("security")).status_code == 200
    assert c2.get(reverse("dashboard:dashboard")).status_code == 302
    assert _events(owner.organization, "sessions_revoked_all")


def test_cannot_revoke_other_users_session(org_a, org_b, owner):
    victim = org_b.owner_user
    cv = Client()
    cv.force_login(victim)
    cv.get(reverse("security"))
    vs = UserSession.objects.get(user=victim)
    c = Client()
    c.force_login(owner)
    c.post(reverse("security_session_revoke", args=[vs.pk]))
    assert Session.objects.filter(session_key=vs.session_key).exists()
    assert cv.get(reverse("security")).status_code == 200
    assert not _events(org_b)


def test_sessions_list_isolated(org_a, org_b, owner):
    cv = Client()
    cv.force_login(org_b.owner_user)
    cv.get(reverse("security"))
    c = Client()
    c.force_login(owner)
    r = c.get(reverse("security"))
    assert all(s.user_id == owner.pk for s in r.context["sessions"])


def test_2fa_events_scoped_to_org(org_a, org_b, owner):
    _enable(owner)
    assert _events(org_a) and not _events(org_b)


def test_require_2fa_for_admins_forces_enrollment(org_a, owner):
    org_a.require_2fa_for_admins = True
    org_a.save()
    member = make_member(org_a, "viewer", "viewer1")
    c = Client()
    c.force_login(owner)
    r = c.get(reverse("dashboard:dashboard"))
    assert r.status_code == 302 and r.url == reverse("security")
    assert c.get(reverse("security")).status_code == 200
    cm = Client()
    cm.force_login(member)
    assert not twofactor.must_enroll(member)
    _enable(owner)
    assert c.get(reverse("dashboard:dashboard")).status_code == 200


def test_require_2fa_does_not_leak_to_other_org(org_a, org_b):
    org_a.require_2fa_for_admins = True
    org_a.save()
    assert not twofactor.must_enroll(org_b.owner_user)


def test_org_setting_change_logged(client, owner, org_a):
    client.force_login(owner)
    r = client.post(reverse("setting:view_settings"), {
        "name": "A", "seller_name": "", "vat_number": "", "vat_rate": "15.00",
        "timezone": "Asia/Riyadh", "require_2fa_for_admins": "on",
    })
    org_a.refresh_from_db()
    assert org_a.require_2fa_for_admins, r.content[:300]
    assert _events(org_a, "org_2fa_requirement_changed")


def test_password_policy_min_length_and_common(db):
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    for bad in ("short1", "password1234", "qwertyuiop12", "12345678901234"):
        with pytest.raises(ValidationError):
            validate_password(bad)
    validate_password("correct-horse-battery")


def test_register_enforces_policy(client, db):
    base = {"org_name": "X", "username": "newu", "email": "n@example.com"}
    r = client.post(reverse("register"), {**base, "password": "short123", "password2": "short123"})
    assert r.status_code == 200
    from accounts.models import User
    assert not User.objects.filter(username="newu").exists()
