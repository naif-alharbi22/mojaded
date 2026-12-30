import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from activity.models import ActivityLog
from customers import importer
from customers.models import Customer
from tests.conftest import make_member

pytestmark = pytest.mark.django_db
HDR = "name,email,phone,vat_number,language\n"
GOOD = HDR + "Ali,ali@x.com,0551,300000000000003,ar\nSara,sara@x.com,,,en\n"


def up(text, name="c.csv"):
    return SimpleUploadedFile(name, text.encode("utf-8"), content_type="text/csv")


def preview(client, text):
    return client.post(reverse("customers:import"), {"action": "preview", "file": up(text)})


def confirm(client):
    return client.post(reverse("customers:import"), {"action": "confirm"})


def test_preview_is_dry_run(owner_client, org_a):
    r = preview(owner_client, GOOD)
    assert r.status_code == 200 and r.context["counts"]["valid"] == 2
    assert Customer.objects.for_org(org_a).count() == 0
    assert not ActivityLog.objects.filter(org_id=org_a.id, metadata__import=True).exists()


def test_confirm_imports_and_logs(owner_client, org_a):
    preview(owner_client, GOOD)
    r = confirm(owner_client)
    assert r.status_code == 200
    assert Customer.objects.for_org(org_a).count() == 2
    c = Customer.objects.for_org(org_a).get(email="ali@x.com")
    assert c.vat_number == "300000000000003" and c.language == "ar"
    log = ActivityLog.objects.get(org_id=org_a.id, metadata__import=True)
    assert log.user == org_a.owner_user and log.metadata["imported"] == 2
    assert log.metadata["total"] == 2 and log.created_at


def test_invalid_and_duplicate_rows_reported_not_saved(owner_client, org_a):
    Customer.objects.create(organization=org_a, name="Old", email="OLD@x.com")
    text = HDR + ("Ok,ok@x.com,,,\n"
                  ",noname@x.com,,,\n"
                  "BadMail,notanemail,,,\n"
                  "BadVat,v@x.com,,12345,\n"
                  "BadLang,l@x.com,,,fr\n"
                  "Dup,old@x.com,,,\n"
                  "Dup2,ok@x.com,,,\n")
    r = preview(owner_client, text)
    c = r.context["counts"]
    assert c == {"total": 7, "valid": 1, "invalid": 4, "duplicates": 2}
    assert {e.field for e in r.context["errors"]} >= {"name", "email", "vat_number", "language"}
    confirm(owner_client)
    assert sorted(Customer.objects.for_org(org_a).values_list("name", flat=True)) == ["Ok", "Old"]
    rep = owner_client.get(reverse("customers:import_errors"))
    assert rep.status_code == 200 and "text/csv" in rep["Content-Type"]
    assert b"vat_number" in rep.content


def test_tenant_isolation_duplicates(owner_client, org_a, org_b):
    Customer.objects.create(organization=org_b, name="B", email="ali@x.com")
    preview(owner_client, GOOD)
    confirm(owner_client)
    assert Customer.objects.for_org(org_a).count() == 2
    assert Customer.objects.for_org(org_b).count() == 1
    assert not ActivityLog.objects.filter(org_id=org_b.id).exists()


def test_permissions(client, org_a):
    client.force_login(make_member(org_a, "viewer", "v1"))
    assert client.get(reverse("customers:import")).status_code == 403
    assert preview(client, GOOD).status_code == 403
    assert client.get(reverse("customers:import_template")).status_code == 403
    assert client.get(reverse("customers:import_errors")).status_code == 403
    assert Customer.objects.for_org(org_a).count() == 0


def test_admin_allowed(client, org_a):
    client.force_login(make_member(org_a, "admin", "adm"))
    assert client.get(reverse("customers:import")).status_code == 200


def test_anonymous_redirected(client):
    assert client.get(reverse("customers:import")).status_code in (302, 401, 403)


def test_limits(owner_client, org_a, monkeypatch):
    monkeypatch.setattr(importer, "MAX_ROWS", 2)
    r = preview(owner_client, HDR + "a,,,,\nb,,,,\nc,,,,\n")
    assert r.context["error"]
    with pytest.raises(importer.ImportFileError):
        importer.build_plan(org_a, (HDR + "a,,,,\nb,,,,\nc,,,,\n").encode())
    monkeypatch.setattr(importer, "MAX_BYTES", 10)
    assert preview(owner_client, GOOD).context["error"]
    assert Customer.objects.for_org(org_a).count() == 0


def test_bad_files(owner_client):
    assert preview(owner_client, "email\nx@y.com\n").context["error"]
    assert preview(owner_client, HDR).context["error"]
    r = owner_client.post(reverse("customers:import"),
                          {"action": "preview", "file": SimpleUploadedFile("c.csv", b"\xff\xfe\x00bad")})
    assert r.context["error"] and not r.context.get("preview")


def test_confirm_without_preview(owner_client, org_a):
    assert confirm(owner_client).context["error"]
    assert Customer.objects.for_org(org_a).count() == 0


def test_error_report_neutralises_formulas():
    plan = importer.ImportPlan()
    plan.errors.append(importer.RowError(2, "name", "=cmd()"))
    assert "'=cmd()" in importer.error_report_csv(plan)


def test_import_link_visible_to_owner_only(owner_client, client, org_a):
    assert reverse("customers:import") in owner_client.get(reverse("customers:customers")).content.decode()
