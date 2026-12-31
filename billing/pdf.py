"""Server-side PDF for invoices and credit notes (bilingual Arabic RTL + English).

The PDF is rendered from the stored, issued document only: nothing here writes to the
invoice, and totals/VAT are printed exactly as persisted (no recomputation).
"""
import io
import re
from pathlib import Path

import arabic_reshaper
import segno
from bidi.algorithm import get_display
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from django.conf import settings

from billing.services import zatca_qr_payload

FONT_DIR = Path(__file__).resolve().parent / "fonts"
AR, AR_B = "NotoSansArabic", "NotoSansArabic-Bold"
_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
_registered = {}
_reshaper = arabic_reshaper.ArabicReshaper()


def _fonts():
    if not _registered:
        for name, fn in ((AR, "NotoSansArabic-Regular.ttf"), (AR_B, "NotoSansArabic-Bold.ttf")):
            pdfmetrics.registerFont(TTFont(name, str(FONT_DIR / fn)))
            _registered[name] = pdfmetrics.getFont(name).face.charToGlyph
    return _registered


def has_arabic(text):
    return bool(_ARABIC.search(text or ""))


def shape(text):
    """Return the visual-order string (shaped + bidi-reordered) for drawing LTR."""
    text = str(text or "")
    if not has_arabic(text):
        return text
    return get_display(_reshaper.reshape(text))


def _runs(visual, bold):
    ar = AR_B if bold else AR
    latin = "Helvetica-Bold" if bold else "Helvetica"
    glyphs = _fonts()[ar]
    runs = []
    for ch in visual:
        f = ar if (ord(ch) in glyphs and (has_arabic(ch) or ord(ch) > 0x2000 or ch.isdigit() or ch == " " and runs and runs[-1][0] == ar)) else latin
        if runs and runs[-1][0] == f:
            runs[-1][1] += ch
        else:
            runs.append([f, ch])
    return runs


def _width(visual, size, bold):
    return sum(pdfmetrics.stringWidth(t, f, size) for f, t in _runs(visual, bold))


def text(c, x, y, value, *, size=9, bold=False, align="left"):
    """Draw ``value`` at (x, y); ``align`` is left / right / center of x. Arabic is shaped."""
    visual = shape(value)
    w = _width(visual, size, bold)
    if align == "right":
        x -= w
    elif align == "center":
        x -= w / 2
    for f, t in _runs(visual, bold):
        c.setFont(f, size)
        c.drawString(x, y, t)
        x += pdfmetrics.stringWidth(t, f, size)


def labelled_right(c, x, y, label, value, *, size=9):
    """Right-aligned ``label: value`` where the value is shaped on its own, so digits and
    dates keep their LTR order inside an RTL line."""
    lab = f"{label}:"
    text(c, x, y, lab, size=size, align="right")
    text(c, x - _width(shape(lab), size, False) - 4, y, value, size=size, align="right")


def _money(v):
    return f"{v:,.2f}"


def _qr(c, payload, x, y, size):
    m = segno.make(payload, error="m")
    rows = [list(r) for r in m.matrix]
    n = len(rows)
    cell = size / (n + 2)
    c.setFillColorRGB(0, 0, 0)
    for r, row in enumerate(rows):
        for col, bit in enumerate(row):
            if bit:
                c.rect(x + (col + 1) * cell, y + size - (r + 2) * cell, cell, cell, stroke=0, fill=1)


def _render(*, title_ar, title_en, number, org, meta, customer_lines, rows, totals, qr_payload, note=None):
    _fonts()
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"{title_en} {number}")
    W, H = A4
    L, R = 40, W - 40
    y = H - 50
    text(c, L, y, org.seller_name or org.name, size=14, bold=True)
    if org.seller_name_ar:
        text(c, R, y, org.seller_name_ar, size=14, bold=True, align="right")
    y -= 16
    text(c, L, y, f"VAT No.: {org.vat_number or '-'}", size=9)
    labelled_right(c, R, y, "الرقم الضريبي", org.vat_number or "-")
    if org.commercial_registration:
        y -= 12
        text(c, L, y, f"CR No.: {org.commercial_registration}")
        labelled_right(c, R, y, "السجل التجاري", org.commercial_registration)
    if org.address:
        y -= 12
        text(c, L, y, org.address)
    y -= 14
    c.line(L, y, R, y)
    y -= 26
    text(c, L, y, title_en, size=16, bold=True)
    text(c, R, y, title_ar, size=16, bold=True, align="right")
    y -= 16
    text(c, L, y, number, size=11, bold=True)
    y -= 18
    for en, ar, val in meta + customer_lines:
        text(c, L, y, f"{en}: {val}")
        labelled_right(c, R, y, ar, val)
        y -= 13
    if note:
        text(c, L, y, f"Reason: {note}")
        labelled_right(c, R, y, "السبب", note)
        y -= 13
    y -= 8
    c.setFillColorRGB(.93, .93, .93)
    c.rect(L, y - 4, R - L, 16, stroke=0, fill=1)
    c.setFillColorRGB(0, 0, 0)
    text(c, L + 4, y, "Description", bold=True)
    cur = settings.PAYMENTS_CURRENCY
    text(c, R - 4, y, f"Amount ({cur})", bold=True, align="right")
    text(c, (L + R) / 2, y, f"الوصف / المبلغ ({cur})", bold=True, align="center")
    y -= 18
    for desc, amount in rows:
        text(c, L + 4, y, desc)
        text(c, R - 4, y, amount, align="right")
        y -= 14
    c.line(L, y + 6, R, y + 6)
    y -= 12
    for en, ar, val, bold in totals:
        text(c, R - 330, y, en, bold=bold)
        text(c, R - 90, y, ar, bold=bold, align="right")
        text(c, R - 4, y, f"{val} {cur}" if en == "Total" else val, bold=bold, align="right")
        y -= 14
    _qr(c, qr_payload, L, 40, 110)
    c.showPage()
    c.save()
    return buf.getvalue()


def _customer_lines(invoice):
    sub = invoice.subscription
    if not sub:
        return []
    cust = sub.customer
    lines = [("Customer", "العميل", cust.fiscal_name)]
    if cust.vat_number:
        lines.append(("Customer VAT No.", "الرقم الضريبي للعميل", cust.vat_number))
    return lines


def _vat_label(doc, invoice):
    rate = f"{doc.vat_rate.normalize():f}%"
    return f"VAT ({rate})", f"ضريبة القيمة المضافة ({rate})"


def invoice_pdf(invoice):
    org = invoice.organization
    rows = [((invoice.subscription.plan.name if invoice.subscription and invoice.subscription.plan
              else "Manual / يدوي"), _money(invoice.fixed_charges))]
    for u in invoice.usage_lines.all():
        rows.append((f"{u.item_name} ({u.units_used} - {u.included_units}) x {u.unit_price}", _money(u.subtotal)))
    if invoice.discount_amount:
        rows.append((f"Discount / الخصم {invoice.coupon_code}".strip(), "-" + _money(invoice.discount_amount)))
    vat_en, vat_ar = _vat_label(invoice, invoice)
    totals = [("Subtotal", "المجموع قبل الضريبة", _money(invoice.subtotal), False),
              (vat_en, vat_ar, _money(invoice.tax_amount), False),
              ("Total", "الإجمالي", _money(invoice.total), True)]
    return _render(
        title_ar="فاتورة ضريبية", title_en="Tax Invoice", number=invoice.display_number, org=org,
        meta=[("Date", "التاريخ", invoice.issue_date.strftime("%Y-%m-%d")),
              ("Due", "الاستحقاق", invoice.due_date.strftime("%Y-%m-%d"))],
        customer_lines=_customer_lines(invoice), rows=rows, totals=totals,
        qr_payload=zatca_qr_payload(invoice))


def credit_note_pdf(note):
    invoice = note.invoice
    vat_en, vat_ar = _vat_label(note, invoice)
    return _render(
        title_ar="إشعار دائن ضريبي", title_en="Tax Credit Note", number=note.display_number, org=note.organization,
        meta=[("Date", "التاريخ", note.created_at.strftime("%Y-%m-%d")),
              ("Original invoice", "الفاتورة الأصلية", invoice.display_number)],
        customer_lines=_customer_lines(invoice), note=note.reason,
        rows=[(note.reason, _money(note.subtotal))],
        totals=[("Subtotal", "المجموع قبل الضريبة", _money(note.subtotal), False),
                (vat_en, vat_ar, _money(note.tax_amount), False),
                ("Total", "الإجمالي", _money(note.amount), True)],
        qr_payload=zatca_qr_payload(note))
