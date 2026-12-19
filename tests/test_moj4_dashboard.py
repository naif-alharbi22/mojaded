import pytest
from django.test import Client

from accounts.models import Role, User
from common.testing import make_org

pytestmark = pytest.mark.django_db


def test_dashboard_renders_without_active_status_row():
    org, owner = make_org()
    c = Client(); c.force_login(owner)
    r = c.get("/dashboard/")
    assert r.status_code == 200


def test_dashboard_denied_without_permission():
    org, owner = make_org()
    role = Role.objects.create(organization=org, name="r", slug="r", permissions=[])
    u = User.objects.create_user(username="u", password="x", organization=org, role=role)
    c = Client(); c.force_login(u)
    r = c.get("/dashboard/")
    assert b"dashboard-ok" not in r.content
    assert "total_subscriptions" not in (r.context or {})


def test_dashboard_user_without_org_denied():
    u = User.objects.create_user(username="noorg", password="x")
    c = Client(); c.force_login(u)
    r = c.get("/dashboard/")
    assert "total_subscriptions" not in (r.context or {})


def test_dashboard_counts_only_own_org():
    from common.testing import active_status, make_subscription
    org_a, owner_a = make_org("a")
    org_b, _ = make_org("b")
    st = active_status()
    make_subscription(org_a, status=st)
    make_subscription(org_b, status=st)
    make_subscription(org_b, status=st)
    c = Client(); c.force_login(owner_a)
    r = c.get("/dashboard/")
    assert r.context["total_subscriptions"] == 1
    assert r.context["active_subscriptions"] == 1
