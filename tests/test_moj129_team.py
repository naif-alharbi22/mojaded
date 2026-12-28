import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from accounts import team
from accounts.models import Invitation, Role, User
from activity.models import ActivityLog
from billing.models import Invoice
from tests.conftest import make_member

pytestmark = pytest.mark.django_db


def _role(org, slug):
    return Role.objects.get(organization=org, slug=slug)


def _logs(org, action):
    return ActivityLog.objects.filter(org_id=uuid.UUID(int=org.id), action=action)


# ---- role matrix -------------------------------------------------------

def test_accountant_matrix(org_a, data_a, client):
    acct = make_member(org_a, "accountant", "acct")
    client.force_login(acct)
    inv = data_a[3]
    assert client.get(reverse("billing:billing")).status_code == 200
    assert client.get(reverse("billing:invoice_detail", args=[inv.id])).status_code == 200
    # credit note allowed (permission passes; not a 403)
    assert client.get(reverse("billing:credit_note", args=[inv.id])).status_code != 403
    # settings / ZATCA / new invoice / mark paid / users forbidden
    assert client.get(reverse("setting:view_settings")).status_code == 403
    assert client.post(reverse("setting:zatca_step", args=["seller"])).status_code == 403
    assert client.get(reverse("setting:users_list")).status_code == 403
    assert client.post(reverse("billing:new_invoices")).status_code == 403
    assert client.post(reverse("billing:mark_paid", args=[inv.id])).status_code == 403
    assert client.post(reverse("billing:zatca_retry", args=[1])).status_code == 403


@pytest.mark.parametrize("slug", ["viewer", "manager"])
def test_no_credit_for_viewer_and_manager(org_a, data_a, client, slug):
    client.force_login(make_member(org_a, slug, "u-" + slug))
    assert client.get(reverse("billing:credit_note", args=[data_a[3].id])).status_code == 403
    assert client.get(reverse("setting:invite_member")).status_code == 403


def test_viewer_read_only_reports_but_no_settings(org_a, client):
    client.force_login(make_member(org_a, "viewer", "vv"))
    assert client.get(reverse("billing:billing")).status_code == 200
    assert client.get(reverse("setting:zatca_step", args=["seller"])).status_code == 403


# ---- invite lifecycle --------------------------------------------------

def test_invite_creates_hashed_token_email_and_log(org_a):
    inv, token = team.invite(org_a, org_a.owner_user, "New@Example.com", _role(org_a, "accountant"), "en")
    assert inv.token_hash != token and inv.email == "new@example.com"
    assert len(mail.outbox) == 1 and token in mail.outbox[0].body
    assert "invited you" in mail.outbox[0].body
    log = _logs(org_a, "invited").get()
    assert log.user == org_a.owner_user and log.metadata["role"] == {"old": None, "new": "accountant"}


def test_invite_arabic_email(org_a):
    team.invite(org_a, org_a.owner_user, "ar@example.com", _role(org_a, "viewer"), "ar")
    assert "دعاك" in mail.outbox[0].body


def test_accept_flow_new_account_single_use(org_a, client):
    _, token = team.invite(org_a, org_a.owner_user, "n@example.com", _role(org_a, "accountant"))
    url = reverse("accept_invite", args=[token])
    assert client.get(url).status_code == 200
    r = client.post(url, {"username": "newbie", "password": "Str0ng-pass-99", "password2": "Str0ng-pass-99"})
    assert r.status_code == 302
    u = User.objects.get(username="newbie")
    assert u.organization == org_a and u.role.slug == "accountant"
    assert _logs(org_a, "invite_accepted").count() == 1
    client.logout()
    assert client.get(url).status_code == 404  # single-use


def test_accept_wrong_password_rules(org_a, client):
    _, token = team.invite(org_a, org_a.owner_user, "n@example.com", _role(org_a, "viewer"))
    r = client.post(reverse("accept_invite", args=[token]), {"username": "x", "password": "1", "password2": "1"})
    assert r.status_code == 400 and not User.objects.filter(username="x").exists()


def test_expired_invite_rejected(org_a, client):
    inv, token = team.invite(org_a, org_a.owner_user, "e@example.com", _role(org_a, "viewer"))
    Invitation.objects.filter(pk=inv.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert client.get(reverse("accept_invite", args=[token])).status_code == 404
    with pytest.raises(team.TeamError):
        team.accept(token, User.objects.create_user("e", "e@example.com", "pw-12345"))


def test_accept_email_mismatch_and_other_org(org_a, org_b):
    _, token = team.invite(org_a, org_a.owner_user, "m@example.com", _role(org_a, "viewer"))
    with pytest.raises(team.TeamError) as e:
        team.accept(token, User.objects.create_user("o", "other@example.com", "pw-12345"))
    assert e.value.code == "email_mismatch"
    member_b = make_member(org_b, "viewer", "mb")
    member_b.email = "m@example.com"
    member_b.save()
    with pytest.raises(team.TeamError) as e:
        team.accept(token, member_b)
    assert e.value.code == "other_org"


def test_reinvite_revokes_previous(org_a):
    _, t1 = team.invite(org_a, org_a.owner_user, "r@example.com", _role(org_a, "viewer"))
    team.invite(org_a, org_a.owner_user, "r@example.com", _role(org_a, "viewer"))
    assert team.get_pending(t1) is None


def test_admin_cannot_grant_owner_role(org_a):
    admin = make_member(org_a, "admin", "adm")
    with pytest.raises(team.TeamError) as e:
        team.invite(org_a, admin, "x@example.com", _role(org_a, "owner"))
    assert e.value.code == "owner_only"


# ---- change role / removal / last owner --------------------------------

def test_change_role_logs_before_after(org_a):
    m = make_member(org_a, "viewer", "m1")
    team.change_role(org_a, org_a.owner_user, m.id, _role(org_a, "accountant"))
    m.refresh_from_db()
    assert m.role.slug == "accountant"
    log = _logs(org_a, "role_changed").get()
    assert log.metadata["role"] == {"old": "viewer", "new": "accountant"} and log.user == org_a.owner_user


def test_remove_member_logs_and_revokes_access(org_a, client):
    m = make_member(org_a, "viewer", "m2")
    team.remove_member(org_a, org_a.owner_user, m.id)
    m.refresh_from_db()
    assert m.organization is None and m.role is None
    assert _logs(org_a, "removed").get().metadata["role"] == {"old": "viewer", "new": None}


def test_primary_owner_cannot_be_demoted_or_removed(org_a):
    admin = make_member(org_a, "admin", "adm2")
    for fn in (lambda: team.change_role(org_a, admin, org_a.owner_id, _role(org_a, "viewer")),
               lambda: team.remove_member(org_a, admin, org_a.owner_id)):
        with pytest.raises(team.TeamError) as e:
            fn()
        assert e.value.code == "last_owner"


def test_admin_cannot_demote_or_remove_co_owner(org_a):
    admin = make_member(org_a, "admin", "adm3")
    co = make_member(org_a, "owner", "co")
    with pytest.raises(team.TeamError):
        team.change_role(org_a, admin, co.id, _role(org_a, "viewer"))
    with pytest.raises(team.TeamError):
        team.remove_member(org_a, admin, co.id)
    team.change_role(org_a, org_a.owner_user, co.id, _role(org_a, "viewer"))


def test_cannot_change_or_remove_self(org_a):
    admin = make_member(org_a, "admin", "adm4")
    with pytest.raises(team.TeamError):
        team.remove_member(org_a, admin, admin.id)
    with pytest.raises(team.TeamError):
        team.change_role(org_a, admin, admin.id, _role(org_a, "owner"))


# ---- tenant isolation --------------------------------------------------

def test_cross_tenant_member_and_role(org_a, org_b):
    mb = make_member(org_b, "viewer", "mbb")
    with pytest.raises(team.TeamError) as e:
        team.remove_member(org_a, org_a.owner_user, mb.id)
    assert e.value.code == "not_found"
    with pytest.raises(team.TeamError):
        team.change_role(org_a, org_a.owner_user, mb.id, _role(org_a, "viewer"))
    ma = make_member(org_a, "viewer", "maa")
    with pytest.raises(team.TeamError):
        team.change_role(org_a, org_a.owner_user, ma.id, _role(org_b, "admin"))
    with pytest.raises(team.TeamError):
        team.invite(org_a, org_a.owner_user, "z@example.com", _role(org_b, "viewer"))


def test_cross_tenant_revoke_invitation_view(org_a, org_b, owner_client):
    inv, _ = team.invite(org_b, org_b.owner_user, "q@example.com", _role(org_b, "viewer"))
    owner_client.post(reverse("setting:revoke_invitation", args=[inv.id]))
    inv.refresh_from_db()
    assert inv.revoked_at is None


# ---- views -------------------------------------------------------------

def test_invite_view_end_to_end(owner_client, org_a):
    r = owner_client.post(reverse("setting:invite_member"), {
        "email": "v@example.com", "role": _role(org_a, "accountant").id, "language": "en"})
    assert r.status_code == 200 and Invitation.objects.filter(organization=org_a).count() == 1
    r = owner_client.get(reverse("setting:users_list"))
    assert b"v@example.com" in r.content


def test_invite_view_rejects_foreign_role(owner_client, org_a, org_b):
    owner_client.post(reverse("setting:invite_member"), {
        "email": "v@example.com", "role": _role(org_b, "admin").id})
    assert not Invitation.objects.exists()


def test_delete_user_view_removes_not_deletes(owner_client, org_a):
    m = make_member(org_a, "viewer", "m3")
    owner_client.delete(reverse("setting:delete_user", args=[m.id]))
    m.refresh_from_db()
    assert m.organization is None
    assert _logs(org_a, "removed").count() == 1
