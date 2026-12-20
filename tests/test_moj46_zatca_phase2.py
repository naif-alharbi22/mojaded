import threading
from xml.etree import ElementTree as ET

import pytest
from django.db import close_old_connections, connection
from django.urls import reverse

from activity.models import ActivityLog
from billing.models import ImmutableRecordError, ZatcaDocument
from billing.services import create_credit_note, record_issued
from billing.zatca import ZATCA_SEED_PIH, generate_document, hash_xml
from customers.forms import CustomerForm

from .conftest import make_data

pytestmark = pytest.mark.django_db

CBC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}"
CAC = "{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}"


def _issue(org, tag):
    c, _p, _s, inv = make_data(org, tag)
    record_issued(inv)
    return c, inv


def test_customer_vat_validation():
    base = {"name": "x", "street": "s", "building_number": "1", "city": "c", "postal_code": "12345", "country": "SA"}
    assert not CustomerForm({**base, "vat_number": "123456789012345"}).is_valid()
    assert not CustomerForm({**base, "vat_number": "30000000000003x"}).is_valid()
    assert CustomerForm({**base, "vat_number": "300000000000003"}).is_valid()
    # VAT set requires address
    f = CustomerForm({"name": "x", "vat_number": "300000000000003"})
    assert not f.is_valid() and "street" in f.errors
    assert CustomerForm({"name": "x"}).is_valid()


def test_invoice_xml_content_and_totals(org_a):
    c, inv = _issue(org_a, "a")
    org_a.vat_number = "311111111111113"
    org_a.save()
    doc = inv.zatca_document
    root = ET.fromstring(doc.xml)
    assert root.find(f"{CBC}InvoiceTypeCode").text == "388"
    assert root.find(f"{CBC}UUID").text == str(doc.uuid)
    assert root.find(f"{CBC}ID").text == inv.display_number
    legal = root.find(f"{CAC}LegalMonetaryTotal")
    assert legal.find(f"{CBC}TaxExclusiveAmount").text == f"{inv.subtotal:.2f}"
    assert legal.find(f"{CBC}PayableAmount").text == f"{inv.amount:.2f}"
    tax = root.find(f"{CAC}TaxTotal")
    assert tax.find(f"{CBC}TaxAmount").text == f"{inv.tax_amount:.2f}"
    assert root.find(f"{CAC}AccountingSupplierParty") is not None
    assert root.find(f"{CAC}AccountingCustomerParty") is not None
    assert doc.document_hash == hash_xml(doc.xml)


def test_b2b_vs_b2c(org_a, org_b):
    c, inv = _issue(org_a, "a")
    assert inv.zatca_document.is_standard is False
    assert 'name="0100000"' in inv.zatca_document.xml
    c2, inv2 = _issue(org_b, "b")
    c2.vat_number, c2.street, c2.city = "300000000000003", "Main & St", "Riyadh"
    c2.save()
    c3, inv3 = _issue(org_b, "b2")
    c3.vat_number, c3.street, c3.building_number = "300000000000003", "Main & St", "1234"
    c3.city, c3.postal_code = "Riyadh", "12345"
    c3.save()
    _s = inv3.subscription
    from billing.models import Invoice
    from decimal import Decimal
    inv4 = Invoice.objects.create(organization=org_b, subscription=_s, amount=Decimal("11.50"),
                                  subtotal=Decimal("10.00"), tax_amount=Decimal("1.50"),
                                  vat_rate=Decimal("15"), due_date=inv3.due_date)
    d = generate_document(inv4)
    assert d.is_standard and 'name="0200000"' in d.xml
    root = ET.fromstring(d.xml)
    buyer = root.find(f"{CAC}AccountingCustomerParty")
    assert "300000000000003" in d.xml and "Main &amp; St" in d.xml
    assert buyer.find(f".//{CBC}CityName").text == "Riyadh"


def test_icv_gapless_and_hash_chain(org_a):
    _c, inv1 = _issue(org_a, "a")
    _p = inv1.subscription
    _c2, inv2 = _issue(org_a, "a2")
    note = create_credit_note(inv2, reason="r", amount="5.00")
    docs = list(ZatcaDocument.objects.filter(organization=org_a).order_by("icv"))
    assert [d.icv for d in docs] == [1, 2, 3]
    assert docs[0].pih == ZATCA_SEED_PIH
    assert docs[1].pih == docs[0].document_hash
    assert docs[2].pih == docs[1].document_hash
    assert note.zatca_document.icv == 3


def test_credit_note_references_original(org_a):
    _c, inv = _issue(org_a, "a")
    note = create_credit_note(inv, reason="oops", amount="4.00")
    root = ET.fromstring(note.zatca_document.xml)
    assert root.find(f"{CBC}InvoiceTypeCode").text == "381"
    ref = root.find(f"{CAC}BillingReference/{CAC}InvoiceDocumentReference/{CBC}ID")
    assert ref.text == inv.display_number
    assert root.find(f"{CAC}LegalMonetaryTotal/{CBC}PayableAmount").text == f"{note.amount:.2f}"


def test_immutable_and_idempotent(org_a):
    _c, inv = _issue(org_a, "a")
    doc = inv.zatca_document
    xml = doc.xml
    assert generate_document(inv).pk == doc.pk
    doc.xml = "<x/>"
    with pytest.raises(ImmutableRecordError):
        doc.save()
    with pytest.raises(ImmutableRecordError):
        doc.delete()
    with pytest.raises(ImmutableRecordError):
        ZatcaDocument.objects.filter(pk=doc.pk).delete()
    with pytest.raises(ImmutableRecordError):
        ZatcaDocument.objects.filter(pk=doc.pk).update(xml="z")
    doc.refresh_from_db()
    assert doc.xml == xml


def test_activity_log_entries(org_a):
    _c, inv = _issue(org_a, "a")
    note = create_credit_note(inv, reason="r", amount="3.00")
    logs = ActivityLog.objects.filter(org_id=org_a.id, action="xml_generated")
    assert logs.count() == 2
    inv_log = logs.get(entity_type="invoice")
    assert inv_log.metadata["icv"] == 1 and inv_log.metadata["uuid"] == str(inv.zatca_document.uuid)
    assert logs.filter(entity_type="credit_note").exists() and note.zatca_document.icv == 2


def test_download_xml_and_tenant_isolation(owner_client, org_a, org_b):
    _c, inv = _issue(org_a, "a")
    note = create_credit_note(inv, reason="r", amount="3.00")
    r = owner_client.get(reverse("billing:invoice_xml", args=[inv.id]))
    assert r.status_code == 200 and r["Content-Type"].startswith("application/xml")
    assert r.content.decode() == inv.zatca_document.xml
    assert owner_client.get(reverse("billing:credit_note_xml", args=[note.id])).status_code == 200
    _c, other = _issue(org_b, "b")
    other_note = create_credit_note(other, reason="r", amount="3.00")
    assert owner_client.get(reverse("billing:invoice_xml", args=[other.id])).status_code == 404
    assert owner_client.get(reverse("billing:credit_note_xml", args=[other_note.id])).status_code == 404


def test_chains_are_per_organization(org_a, org_b):
    _issue(org_a, "a")
    _c, inv_b = _issue(org_b, "b")
    assert inv_b.zatca_document.icv == 1 and inv_b.zatca_document.pih == ZATCA_SEED_PIH


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor == "sqlite", reason="needs row locks (PostgreSQL)")
def test_icv_concurrency(org_a):
    from billing.models import Invoice
    c, _p, sub, _i = make_data(org_a, "c")
    invs = [Invoice.objects.create(organization=org_a, subscription=sub, amount="10.00",
                                   due_date=sub.next_billing_date) for _ in range(8)]
    errs = []

    def run(i):
        try:
            generate_document(i)
        except Exception as e:  # pragma: no cover
            errs.append(e)
        finally:
            close_old_connections()

    ts = [threading.Thread(target=run, args=(i,)) for i in invs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    docs = list(ZatcaDocument.objects.filter(organization=org_a).order_by("icv"))
    assert [d.icv for d in docs] == list(range(1, 9))
    for prev, cur in zip(docs, docs[1:]):
        assert cur.pih == prev.document_hash
