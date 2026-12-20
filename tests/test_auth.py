import pytest
from django.urls import reverse

PROTECTED = [
    "dashboard:dashboard", "customers:customers", "billing:billing",
    "subscriptions:subscriptions", "subscriptions:plans",
    "setting:view_settings", "setting:users_list",
]


@pytest.mark.parametrize("name", PROTECTED)
def test_anonymous_redirected_to_login(client, db, name):
    resp = client.get(reverse(name))
    assert resp.status_code == 302
    assert resp["Location"].startswith(reverse("login"))


@pytest.mark.parametrize("name", ["landing", "login", "register", "forgot_password"])
def test_public_pages_ok(client, db, name):
    assert client.get(reverse(name)).status_code == 200


def test_login_success_and_wrong_password(client, org_a):
    bad = client.post(reverse("login"), {"username": org_a.owner_user.username, "password": "wrong"})
    assert bad.status_code == 200
    assert "_auth_user_id" not in client.session
    ok = client.post(reverse("login"), {"username": org_a.owner_user.username, "password": "pw-12345"})
    assert ok.status_code == 302
    assert "_auth_user_id" in client.session


def test_login_rejects_open_redirect(client, org_a):
    resp = client.post(reverse("login"), {
        "username": org_a.owner_user.username, "password": "pw-12345",
        "next": "https://evil.example.com/",
    })
    assert resp["Location"] == reverse("dashboard:dashboard")


def test_suspended_org_user_cannot_use_app(client, org_a):
    org_a.status = "suspended"
    org_a.save()
    client.force_login(org_a.owner_user)
    resp = client.get(reverse("customers:customers"))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("subscriptions:account_inactive")


def test_register_creates_org_and_owner(client, db):
    from accounts.models import User
    client.post(reverse("register"), {
        "org_name": "Acme", "username": "acme", "email": "a@acme.test",
        "password": "zebra-lantern-orbit-77", "password2": "zebra-lantern-orbit-77",
    })
    user = User.objects.get(username="acme")
    assert user.organization and user.organization.owner_id == user.id


def test_register_password_mismatch_creates_nothing(client, db):
    from accounts.models import User
    client.post(reverse("register"), {
        "org_name": "Acme", "username": "acme", "email": "a@acme.test",
        "password": "secret123", "password2": "different",
    })
    assert not User.objects.filter(username="acme").exists()
