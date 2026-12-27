"""ZATCA Phase 2 foundation: UBL 2.1 XML, ICV counter and previous-invoice-hash chain.

Signing / clearance with a CSID is out of scope; the XML is stored unsigned.
"""
import base64
import hashlib
import uuid as uuidlib
from decimal import Decimal
from xml.sax.saxutils import escape

from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.audit import A, log_invoice
from billing.models import CreditNote, Invoice, ZatcaDocument, ZatcaSequence
from activity.models import ActivityLog
from activity.services import ActivityLogService

# ZATCA seed for the first PIH: base64(hex(sha256("0"))).
ZATCA_SEED_PIH = base64.b64encode(hashlib.sha256(b"0").hexdigest().encode()).decode()

NS = ('xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
      'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
      'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"')


def _e(v):
    return escape(str(v if v is not None else ""))


def _m(v):
    return f"{Decimal(v):.2f}"


def hash_xml(xml):
    """base64(sha256(xml)) — the value chained as the next document's PIH."""
    return base64.b64encode(hashlib.sha256(xml.encode("utf-8")).digest()).decode()


def _customer(invoice):
    sub = invoice.subscription
    return sub.customer if sub else None


def is_standard(invoice):
    c = _customer(invoice)
    return bool(c and c.vat_number)


def _party(tag, name, vat, street="", bldg="", city="", postal="", country="SA"):
    return (
        f"<cac:{tag}><cac:Party>"
        + (f'<cac:PartyIdentification><cbc:ID schemeID="{"VAT" if vat else "NAT"}">{_e(vat)}</cbc:ID></cac:PartyIdentification>' if vat else "")
        + f"<cac:PostalAddress><cbc:StreetName>{_e(street)}</cbc:StreetName>"
          f"<cbc:BuildingNumber>{_e(bldg)}</cbc:BuildingNumber><cbc:CityName>{_e(city)}</cbc:CityName>"
          f"<cbc:PostalZone>{_e(postal)}</cbc:PostalZone>"
          f"<cac:Country><cbc:IdentificationCode>{_e(country or 'SA')}</cbc:IdentificationCode></cac:Country>"
          "</cac:PostalAddress>"
        + (f"<cac:PartyTaxScheme><cbc:CompanyID>{_e(vat)}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>" if vat else "")
        + f"<cac:PartyLegalEntity><cbc:RegistrationName>{_e(name)}</cbc:RegistrationName></cac:PartyLegalEntity>"
          f"</cac:Party></cac:{tag}>"
    )


def build_xml(doc, *, uuid, icv, pih, standard):
    """Render UBL 2.1 for an Invoice (388) or CreditNote (381); totals mirror the printed document."""
    is_cn = isinstance(doc, CreditNote)
    invoice = doc.invoice if is_cn else doc
    org = doc.organization
    cust = _customer(invoice)
    ts = timezone.localtime(doc.created_at or timezone.now())
    issue_date = ts.date().isoformat() if is_cn else invoice.issue_date.isoformat()
    number = doc.display_number
    type_code = "381" if is_cn else "388"
    name_attr = "0200000" if standard else "0100000"
    subtotal, tax, total = Decimal(doc.subtotal), Decimal(doc.tax_amount), Decimal(doc.amount)
    rate = Decimal(doc.vat_rate)
    cat = "S" if rate > 0 else "Z"
    cur = "SAR"

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<Invoice {NS}>",
        "<cbc:ProfileID>reporting:1.0</cbc:ProfileID>",
        f"<cbc:ID>{_e(number)}</cbc:ID>",
        f"<cbc:UUID>{uuid}</cbc:UUID>",
        f"<cbc:IssueDate>{issue_date}</cbc:IssueDate>",
        f"<cbc:IssueTime>{ts.strftime('%H:%M:%S')}</cbc:IssueTime>",
        f'<cbc:InvoiceTypeCode name="{name_attr}">{type_code}</cbc:InvoiceTypeCode>',
        f"<cbc:DocumentCurrencyCode>{cur}</cbc:DocumentCurrencyCode>",
        f"<cbc:TaxCurrencyCode>{cur}</cbc:TaxCurrencyCode>",
    ]
    if is_cn:
        parts.append(f"<cac:BillingReference><cac:InvoiceDocumentReference><cbc:ID>{_e(invoice.display_number)}</cbc:ID>"
                     "</cac:InvoiceDocumentReference></cac:BillingReference>")
        parts.append(f"<cbc:Note>{_e(doc.reason)}</cbc:Note>")
    parts += [
        f'<cac:AdditionalDocumentReference><cbc:ID>ICV</cbc:ID><cbc:UUID>{icv}</cbc:UUID></cac:AdditionalDocumentReference>',
        '<cac:AdditionalDocumentReference><cbc:ID>PIH</cbc:ID><cac:Attachment>'
        f'<cbc:EmbeddedDocumentBinaryObject mimeType="text/plain">{_e(pih)}</cbc:EmbeddedDocumentBinaryObject>'
        "</cac:Attachment></cac:AdditionalDocumentReference>",
        _party("AccountingSupplierParty", org.seller_name or org.name, org.vat_number),
        _party("AccountingCustomerParty", cust.fiscal_name if cust else "", cust.vat_number if cust else "",
               cust.street if cust else "", cust.building_number if cust else "",
               cust.city if cust else "", cust.postal_code if cust else "",
               cust.country if cust else "SA"),
        f'<cac:TaxTotal><cbc:TaxAmount currencyID="{cur}">{_m(tax)}</cbc:TaxAmount>'
        f'<cac:TaxSubtotal><cbc:TaxableAmount currencyID="{cur}">{_m(subtotal)}</cbc:TaxableAmount>'
        f'<cbc:TaxAmount currencyID="{cur}">{_m(tax)}</cbc:TaxAmount>'
        f"<cac:TaxCategory><cbc:ID>{cat}</cbc:ID><cbc:Percent>{_m(rate)}</cbc:Percent>"
        "<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>",
        f'<cac:LegalMonetaryTotal><cbc:LineExtensionAmount currencyID="{cur}">{_m(subtotal)}</cbc:LineExtensionAmount>'
        f'<cbc:TaxExclusiveAmount currencyID="{cur}">{_m(subtotal)}</cbc:TaxExclusiveAmount>'
        f'<cbc:TaxInclusiveAmount currencyID="{cur}">{_m(total)}</cbc:TaxInclusiveAmount>'
        f'<cbc:PayableAmount currencyID="{cur}">{_m(total)}</cbc:PayableAmount></cac:LegalMonetaryTotal>',
        '<cac:InvoiceLine><cbc:ID>1</cbc:ID>'
        f'<cbc:InvoicedQuantity unitCode="PCE">1</cbc:InvoicedQuantity>'
        f'<cbc:LineExtensionAmount currencyID="{cur}">{_m(subtotal)}</cbc:LineExtensionAmount>'
        f'<cac:TaxTotal><cbc:TaxAmount currencyID="{cur}">{_m(tax)}</cbc:TaxAmount>'
        f'<cbc:RoundingAmount currencyID="{cur}">{_m(total)}</cbc:RoundingAmount></cac:TaxTotal>'
        f"<cac:Item><cbc:Name>{_e(number)}</cbc:Name><cac:ClassifiedTaxCategory><cbc:ID>{cat}</cbc:ID>"
        f"<cbc:Percent>{_m(rate)}</cbc:Percent><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"
        "</cac:ClassifiedTaxCategory></cac:Item>"
        f'<cac:Price><cbc:PriceAmount currencyID="{cur}">{_m(subtotal)}</cbc:PriceAmount></cac:Price></cac:InvoiceLine>',
        "</Invoice>",
    ]
    return "".join(parts)


def generate_document(doc, user=None):
    """Create (once) the immutable ZatcaDocument for an invoice/credit note and log it.

    Locks the org's chain head so ICV is gapless and PIH always equals the previous hash.
    Idempotent: an existing document is returned unchanged.
    """
    is_cn = isinstance(doc, CreditNote)
    with transaction.atomic():
        existing = ZatcaDocument.objects.filter(
            **({"credit_note": doc} if is_cn else {"invoice": doc})).first()
        if existing:
            return existing
        ZatcaSequence.objects.get_or_create(organization_id=doc.organization_id)
        seq = ZatcaSequence.objects.select_for_update().get(organization_id=doc.organization_id)
        icv = seq.last_icv + 1
        pih = seq.last_hash or ZATCA_SEED_PIH
        invoice = doc.invoice if is_cn else doc
        standard = is_standard(invoice)
        uid = uuidlib.uuid4()
        xml = build_xml(doc, uuid=uid, icv=icv, pih=pih, standard=standard)
        digest = hash_xml(xml)
        record = ZatcaDocument.objects.create(
            organization_id=doc.organization_id, uuid=uid, icv=icv, pih=pih,
            document_hash=digest, is_standard=standard, xml=xml,
            **({"credit_note": doc} if is_cn else {"invoice": doc}),
        )
        seq.last_icv, seq.last_hash = icv, digest
        seq.save(update_fields=["last_icv", "last_hash"])
        from billing.zatca_submit import queue_submission
        queue_submission(record)
        extra = dict(icv=icv, uuid=str(uid), document_hash=digest, pih=pih,
                     document_type="credit_note" if is_cn else "invoice",
                     document_number=doc.display_number,
                     classification="standard" if standard else "simplified")
        if is_cn:
            ActivityLogService.log(
                org_id=doc.organization_id, action=A.XML_GENERATED,
                entity_type=ActivityLog.EntityType.CREDIT_NOTE, entity_id=doc.pk,
                user=user, metadata={"invoice_number": invoice.display_number, **extra})
        else:
            log_invoice(doc, A.XML_GENERATED, user, **extra)
        return record
