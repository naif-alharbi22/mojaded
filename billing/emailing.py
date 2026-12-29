"""Tenant-branded, editable customer emails (MOJ-134).

Templates are plain text with ``{{ variable }}`` placeholders from a fixed
allowlist. They are never fed to the Django template engine: substitution is a
single regex pass, so neither the template author nor a customer-controlled
value (a name like ``{{ x }}`` or ``{% load %}``) can execute or re-expand
anything. HTML output escapes every value. Nothing here mutates invoices.
"""
import html
import re
from email.utils import formataddr, parseaddr

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils.translation import gettext_noop

from billing.models import EmailTemplate

KEYS = EmailTemplate.KEYS
LANGS = ("ar", "en")
COMMON = ("customer_name", "brand_name")
VARIABLES = {
    "renewal_reminder": COMMON + ("invoice_number", "amount", "due_date", "days", "timing"),
    "payment_failed": COMMON + ("invoice_number", "balance", "pay_url"),
    "receipt": COMMON + ("invoice_number", "amount", "link", "link_days"),
    "credit_note_issued": COMMON + ("credit_note_number", "invoice_number", "amount", "link", "link_days"),
}
LABELS = {
    "renewal_reminder": gettext_noop("Renewal / payment reminder"),
    "payment_failed": gettext_noop("Payment failed"),
    "receipt": gettext_noop("Invoice / receipt"),
    "credit_note_issued": gettext_noop("Credit note issued"),
}
SAMPLE = {
    "customer_name": "Sample Customer", "brand_name": "Your Company", "invoice_number": "INV-0001",
    "credit_note_number": "CN-0001", "amount": "115.00", "balance": "115.00", "due_date": "2026-01-31",
    "days": "3", "link": "https://example.com/invoice/sample", "pay_url": "https://example.com/pay/sample",
    "link_days": "30",
}
TIMING = {
    "ar": {"before": "تستحق بعد {days} أيام", "on_due": "مستحقة اليوم", "after": "متأخرة منذ {days} أيام"},
    "en": {"before": "is due in {days} days", "on_due": "is due today", "after": "is {days} days overdue"},
}
DEFAULTS = {
    "renewal_reminder": {
        "ar": ("تذكير بالفاتورة {{ invoice_number }}",
               "مرحبًا {{ customer_name }}،\n\nفاتورتك رقم {{ invoice_number }} من {{ brand_name }} {{ timing }}.\n"
               "المبلغ: {{ amount }}\nتاريخ الاستحقاق: {{ due_date }}\n\n"
               "يرجى السداد في أقرب وقت. إذا سددت بالفعل فتجاهل هذه الرسالة.\n\n— {{ brand_name }}"),
        "en": ("Reminder: invoice {{ invoice_number }}",
               "Hello {{ customer_name }},\n\nYour invoice {{ invoice_number }} from {{ brand_name }} {{ timing }}.\n"
               "Amount: {{ amount }}\nDue date: {{ due_date }}\n\n"
               "Please pay as soon as possible. If you have already paid, ignore this message.\n\n— {{ brand_name }}"),
    },
    "payment_failed": {
        "ar": ("تعذّر سداد الفاتورة {{ invoice_number }}",
               "مرحبًا {{ customer_name }}،\n\nلم نتمكن من تحصيل دفعة الفاتورة {{ invoice_number }} من {{ brand_name }}.\n"
               "المبلغ المتبقي: {{ balance }}\nيمكنك السداد بأمان عبر الرابط: {{ pay_url }}\n\n— {{ brand_name }}"),
        "en": ("Payment problem on invoice {{ invoice_number }}",
               "Hello {{ customer_name }},\n\nWe could not collect the payment for invoice {{ invoice_number }} from {{ brand_name }}.\n"
               "Outstanding balance: {{ balance }}\nPay securely here: {{ pay_url }}\n\n— {{ brand_name }}"),
    },
    "receipt": {
        "ar": ("الفاتورة {{ invoice_number }} من {{ brand_name }}",
               "مرحبًا {{ customer_name }}،\n\nأصدرت {{ brand_name }} لك الفاتورة {{ invoice_number }}.\nالمبلغ: {{ amount }}\n\n"
               "لعرض المستند أو طباعته:\n{{ link }}\n\nهذا الرابط صالح لمدة {{ link_days }} يومًا.\n\n— {{ brand_name }}"),
        "en": ("Invoice {{ invoice_number }} from {{ brand_name }}",
               "Hello {{ customer_name }},\n\n{{ brand_name }} has issued you invoice {{ invoice_number }}.\nAmount: {{ amount }}\n\n"
               "View or print the document:\n{{ link }}\n\nThis link is valid for {{ link_days }} days.\n\n— {{ brand_name }}"),
    },
    "credit_note_issued": {
        "ar": ("إشعار دائن {{ credit_note_number }} من {{ brand_name }}",
               "مرحبًا {{ customer_name }}،\n\nأصدرت {{ brand_name }} لك إشعارًا دائنًا رقم {{ credit_note_number }} "
               "على الفاتورة {{ invoice_number }}.\nالمبلغ: {{ amount }}\n\nلعرض المستند أو طباعته:\n{{ link }}\n\n"
               "هذا الرابط صالح لمدة {{ link_days }} يومًا.\n\n— {{ brand_name }}"),
        "en": ("Credit note {{ credit_note_number }} from {{ brand_name }}",
               "Hello {{ customer_name }},\n\n{{ brand_name }} has issued you credit note {{ credit_note_number }} "
               "against invoice {{ invoice_number }}.\nAmount: {{ amount }}\n\nView or print the document:\n{{ link }}\n\n"
               "This link is valid for {{ link_days }} days.\n\n— {{ brand_name }}"),
    },
}

_PLACEHOLDER = re.compile(r"\{\{(.*?)\}\}", re.S)
_NAME = re.compile(r"^[a-z_]+$")


class TemplateError(ValueError):
    """The template text uses something outside the allowlist."""


def validate(key, subject, body):
    """Raise TemplateError unless every placeholder is allowlisted and nothing else looks like markup."""
    allowed = set(VARIABLES[key])
    for text in (subject, body):
        if "{%" in text or "{#" in text:
            raise TemplateError(gettext_noop("Template tags are not allowed"))
        for inner in _PLACEHOLDER.findall(text):
            name = inner.strip()
            if not _NAME.match(name) or name not in allowed:
                raise TemplateError(name[:40])
        stripped = _PLACEHOLDER.sub("", text)
        if "{{" in stripped or "}}" in stripped:
            raise TemplateError(gettext_noop("Unbalanced braces"))


def _subst(text, values, escape):
    out, pos = [], 0
    for m in _PLACEHOLDER.finditer(text):
        out.append(escape(text[pos:m.start()]))
        out.append(escape(str(values.get(m.group(1).strip(), ""))))
        pos = m.end()
    out.append(escape(text[pos:]))
    return "".join(out)


def _line(s):
    return " ".join(s.split())


def render(subject, body, values):
    """(subject, text_body, html_body) with values substituted in a single, escaped-for-HTML pass."""
    plain = _subst(body, values, lambda s: s)
    subj = _line(_subst(subject, values, lambda s: s))[:200]
    html_body = _subst(body, values, lambda s: html.escape(s, quote=True)).replace("\n", "<br>\n")
    return subj, plain, html_body


def get_template(org, key, lang):
    """The tenant's custom row, or None."""
    return EmailTemplate.objects.filter(organization=org, key=key, language=lang).first()


def effective(org, key, lang):
    """(subject, body, is_custom) for editing/previewing."""
    row = get_template(org, key, lang)
    if row:
        return row.subject, row.body, True
    return (*DEFAULTS[key][lang], False)


def pick_lang(lang):
    return lang if lang in LANGS else "ar"


def brand_name(org):
    return (org.email_brand_name or "").strip() or org.name


def wrap_html(org, lang, inner):
    direction, align = ("rtl", "right") if lang == "ar" else ("ltr", "left")
    logo = ""
    url = (org.logo_url or "").strip()
    if url.lower().startswith("https://"):
        logo = (f'<p><img src="{html.escape(url, quote=True)}" alt="{html.escape(brand_name(org))}" '
                f'style="max-height:56px"></p>')
    return (f'<div dir="{direction}" lang="{lang}" style="direction:{direction};text-align:{align};'
            f'font-family:Tahoma,Arial,sans-serif;font-size:14px;line-height:1.7">{logo}{inner}</div>')


def render_custom(org, key, lang, values):
    """Rendered ``(subject, text, html)`` from the tenant's own template, or None to use the built-in email."""
    lang = pick_lang(lang)
    row = get_template(org, key, lang)
    if row is None:
        return None
    values = {**values, "brand_name": brand_name(org)}
    subject, text, inner = render(row.subject, row.body, values)
    return subject, text, wrap_html(org, lang, inner)


def sender(org):
    name = " ".join((org.email_brand_name or "").split()).replace('"', "")
    if not name:
        return settings.DEFAULT_FROM_EMAIL
    return formataddr((name, parseaddr(settings.DEFAULT_FROM_EMAIL)[1]))


def deliver(org, subject, body, recipients, html_body=None):
    """Send with the tenant's brand name and reply-to. Raises on SMTP failure like send_mail."""
    reply_to = [org.email_reply_to] if org.email_reply_to else None
    msg = EmailMultiAlternatives(subject, body, sender(org), list(recipients), reply_to=reply_to)
    if html_body:
        msg.attach_alternative(html_body, "text/html")
    return msg.send()


def timing_phrase(lang, offset):
    t = TIMING[pick_lang(lang)]
    kind = "before" if offset < 0 else "on_due" if offset == 0 else "after"
    return t[kind].format(days=abs(offset))
