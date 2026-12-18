from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuthThrottle, PasswordResetCode, User

pytestmark = pytest.mark.django_db


@pytest.fixture
def user():
    return User.objects.create_user("alice", "alice@example.com", "S3cretpass!")


def _login(client, username="alice", password="bad"):
    return client.post(reverse("login"), {"username": username, "password": password})


def test_login_throttled_after_five_failures(client, user):
    for _ in range(5):
        assert _login(client).status_code == 200
    # Even the correct password is refused while locked out
    assert _login(client, password="S3cretpass!").status_code == 429


def test_login_success_resets_counter(client, user):
    for _ in range(3):
        _login(client)
    assert _login(client, password="S3cretpass!").status_code == 302
    assert not AuthThrottle.objects.filter(key__startswith="login:").exists()


def test_login_throttle_expires(client, user):
    for _ in range(5):
        _login(client)
    AuthThrottle.objects.update(window_start=timezone.now() - timedelta(hours=1))
    assert _login(client, password="S3cretpass!").status_code == 302


def test_login_throttle_is_per_username(client, user):
    for _ in range(5):
        _login(client)
    other = User.objects.create_user("bob", "bob@example.com", "pw123456")
    assert _login(client, "bob", "pw123456").status_code == 302


def test_reset_code_is_stored_hashed(user):
    obj, code = PasswordResetCode.create_for_user(user)
    assert code not in obj.code_hash
    assert obj.matches(code)
    assert not obj.matches("000000" if code != "000000" else "111111")


def _start_reset(client, email="alice@example.com"):
    client.post(reverse("forgot_password"), {"email": email})
    return mail.outbox


def test_email_contains_code_and_verify_succeeds(client, user):
    outbox = _start_reset(client)
    assert len(outbox) == 1
    code = PasswordResetCode.objects.get(user=user)
    plain = next(w for w in outbox[0].body.split() if w.isdigit() and len(w) == 6)
    assert code.matches(plain)
    r = client.post(reverse("verify_code"), {"code": plain})
    assert r.status_code == 302 and r.url == reverse("reset_password")


def test_correct_code_rejected_after_max_wrong_attempts(client, user):
    outbox = _start_reset(client)
    plain = next(w for w in outbox[0].body.split() if w.isdigit() and len(w) == 6)
    wrong = "000000" if plain != "000000" else "111111"
    for _ in range(PasswordResetCode.MAX_ATTEMPTS):
        client.post(reverse("verify_code"), {"code": wrong})
    r = client.post(reverse("verify_code"), {"code": plain})
    assert r.status_code != 302
    assert "password_reset_code_id" not in client.session


def test_unknown_email_verify_is_throttled_too(client):
    _start_reset(client, "nobody@example.com")
    for _ in range(PasswordResetCode.MAX_ATTEMPTS):
        assert client.post(reverse("verify_code"), {"code": "123456"}).status_code == 200
    assert client.post(reverse("verify_code"), {"code": "123456"}).status_code == 429


def test_smtp_failure_does_not_leak_account_existence(client, user):
    with mock.patch("core.views.send_mail", side_effect=OSError("smtp down")):
        known = client.post(reverse("forgot_password"), {"email": "alice@example.com"})
    with mock.patch("core.views.send_mail", side_effect=OSError("smtp down")):
        unknown = client.post(reverse("forgot_password"), {"email": "ghost@example.com"})
    assert known.status_code == unknown.status_code == 302
    assert known.url == unknown.url


def test_forgot_password_ip_throttle(client):
    for _ in range(5):
        assert client.post(reverse("forgot_password"), {"email": "x@example.com"}).status_code == 302
    assert client.post(reverse("forgot_password"), {"email": "x@example.com"}).status_code == 429


def test_cross_user_code_does_not_verify(client, user):
    other = User.objects.create_user("bob", "bob@example.com", "pw123456")
    _, bob_code = PasswordResetCode.create_for_user(other)
    _start_reset(client)  # session email = alice
    r = client.post(reverse("verify_code"), {"code": bob_code})
    assert r.status_code == 200
    assert "password_reset_code_id" not in client.session
