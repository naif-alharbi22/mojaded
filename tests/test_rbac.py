import pytest
from django.urls import reverse

from accounts.permissions import ALL_PERMISSIONS, has_permission
from customers.models import Customer
from tests.conftest import make_member


def test_owner_has_every_permission(org_a):
    assert all(has_permission(org_a.owner_user, p) for p in ALL_PERMISSIONS)


def test_unknown_permission_fails_closed(org_a):
    assert not has_permission(org_a.owner_user, "nope.nothing")


def test_user_without_role_has_nothing(org_a):
    from accounts.models import User
    u = User.objects.create_user("norole", "n@example.com", "pw-12345")
    u.organization = org_a
    u.save()
    assert not has_permission(u, "customers.view")


def test_viewer_role_is_read_only(org_a):
    viewer = make_member(org_a, "viewer", "v1")
    assert has_permission(viewer, "customers.view")
    assert not has_permission(viewer, "customers.create")
    assert not has_permission(viewer, "users.view")


def test_manager_cannot_manage_users(org_a):
    mgr = make_member(org_a, "manager", "m1")
    assert has_permission(mgr, "customers.edit")
    assert not has_permission(mgr, "users.create")
    assert not has_permission(mgr, "settings.edit")


def test_role_save_strips_invalid_permissions(org_a):
    from accounts.models import Role
    r = Role.objects.create(organization=org_a, name="x", slug="x",
                            permissions=["customers.view", "bogus.perm"])
    assert r.permissions == ["customers.view"]


def test_viewer_can_list_but_not_create_customers(viewer_client, data_a, org_a):
    assert viewer_client.get(reverse("customers:customers")).status_code == 200
    before = Customer.objects.count()
    viewer_client.post(reverse("customers:new_customer"), {"name": "new"})
    assert Customer.objects.count() == before


def test_viewer_denied_user_management_htmx(viewer_client):
    resp = viewer_client.get(reverse("setting:users_list"), HTTP_HX_REQUEST="true")
    assert resp["HX-Reswap"] == "none"


def test_viewer_cannot_delete_customer(viewer_client, data_a):
    cust = data_a[0]
    viewer_client.delete(reverse("customers:delete_customer", args=[cust.id]))
    assert Customer.objects.filter(id=cust.id).exists()
