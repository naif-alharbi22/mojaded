from datetime import date
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import Invoice
from customers.models import Customer
from subscriptions.models import Plan, Subscription
from tests.conftest import make_member

pytestmark = pytest.mark.django_db
HDR = "customer_email,plan_code,start_date,status,next_billing_date\n"


def up(text):
    return SimpleUploadedFile("s.csv", text.encode("utf-8"), content_type="text/csv")


def preview(client, text):
    return client.post(reverse("subscriptions:import"), {"action": "preview", "file": up(text)})


def confirm(client):
    return client.post(reverse("subscriptions:import"), {"action": "confirm"})


@pytest.fixture
def base(org_a):
    c = Customer.objects.create(organization=org_a, name="Ali", email="ali@x.com")
    p = Plan.objects.create(organization=org_a, name="Pro", amount="10.00", billing_cycle="monthly")
    return c, p


def test_preview_is_dry_run(owner_client, org_a, base):
    r = preview(owner_client, HDR + "ali@x.com,Pro,2026-01-15,active,2027-02-15\n")
    assert r.context["counts"]["valid"] == 1
    assert Subscription.objects.for_org(org_a).count() == 0


def test_confirm_imports_logs_no_invoices(owner_client, org_a, base):
    c, p = base
    preview(owner_client, HDR + "ali@x.com,pro,2026-01-15,Past Due,2027-02-15\n")
    confirm(owner_client)
    s = Subscription.objects.for_org(org_a).get()
    assert s.customer == c and s.plan == p and s.status.name == "past_due"
    assert str(s.next_billing_date) == "2027-02-15"
    assert not Invoice.objects.filter(organization=org_a).exists()
    log = ActivityLog.objects.get(org_id=org_a.id, entity_type="subscription", entity_id=s.id, metadata__import=True)
    assert log.user == org_a.owner_user and log.metadata["import"] and log.created_at
    summ = ActivityLog.objects.get(org_id=org_a.id, metadata__import_summary=True)
    assert summ.metadata["imported"] == 1


def test_each_rejection(owner_client, org_a, base, org_b):
    Customer.objects.create(organization=org_b, name="B", email="b@x.com")
    Plan.objects.create(organization=org_b, name="BPlan", amount="5", billing_cycle="monthly")
    text = HDR + ("ali@x.com,Pro,2026-01-15,,\n"
                  "ali@x.com,Pro,2026-02-15,active,\n"      # duplicate in file
                  "nobody@x.com,Pro,2026-01-15,,\n"         # unknown customer
                  "ali@x.com,Nope,2026-01-15,,\n"           # unknown plan
                  "ali@x.com,Pro,15/01/2026,,\n"            # bad date
                  "ali@x.com,Pro,2026-01-15,weird,\n"       # bad status
                  "ali@x.com,Pro,2026-01-15,,2025-01-01\n"  # nb before start
                  "b@x.com,Pro,2026-01-15,,\n"              # other org's customer
                  "ali@x.com,BPlan,2026-01-15,,\n")         # other org's plan
    r = preview(owner_client, text)
    assert r.context["counts"] == {"total": 9, "valid": 1, "invalid": 7, "duplicates": 1}
    assert {e.field for e in r.context["errors"]} >= {"customer_email", "plan_code", "start_date", "status", "next_billing_date"}
    confirm(owner_client)
    assert Subscription.objects.for_org(org_a).count() == 1


def test_duplicate_against_existing_active(owner_client, org_a, base):
    c, p = base
    Subscription.objects.create(organization=org_a, customer=c, plan=p, start_date=date(2026, 1, 1))
    r = preview(owner_client, HDR + "ali@x.com,Pro,2026-03-01,,\n")
    assert r.context["counts"]["duplicates"] == 1


def test_missing_columns_file_error(owner_client):
    r = preview(owner_client, "a,b\n1,2\n")
    assert "error" in r.context


def test_export_content_scoped_and_logged(owner_client, org_a, base, data_b):
    c, p = base
    Subscription.objects.create(organization=org_a, customer=c, plan=p, start_date=date(2026, 1, 1))
    body = owner_client.get(reverse("subscriptions:export", args=["subscriptions"])).content.decode()
    assert "ali@x.com,Pro,2026-01-01" in body and "plan-b" not in body
    body = owner_client.get(reverse("subscriptions:export", args=["customers"])).content.decode()
    assert "ali@x.com" in body and "cust-b" not in body
    assert ActivityLog.objects.filter(org_id=org_a.id, action="exported", metadata__report="customers_export").exists()
    assert owner_client.get(reverse("subscriptions:export", args=["x"])).status_code == 404


def test_permissions(viewer_client, client, org_a):
    for url in (reverse("subscriptions:import"), reverse("subscriptions:import_template"),
                reverse("subscriptions:export", args=["customers"])):
        assert viewer_client.get(url).status_code == 403
    assert viewer_client.post(reverse("subscriptions:import"), {"action": "confirm"}).status_code == 403
    client.logout()
    assert client.get(reverse("subscriptions:import")).status_code in (302, 401, 403)


def test_admin_allowed(client, org_a):
    client.force_login(make_member(org_a, "admin", "adm"))
    assert client.get(reverse("subscriptions:import")).status_code == 200
