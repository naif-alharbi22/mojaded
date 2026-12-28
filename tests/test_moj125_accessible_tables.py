import re
from html.parser import HTMLParser

import pytest
from django.conf import settings
from django.urls import reverse

from tests.conftest import make_org

pytestmark = pytest.mark.django_db

SCREENS = [
    ("billing:billing", {}),
    ("billing:invoice_detail", {"invoice_id": "INV"}),
    ("subscriptions:subscriptions", {}),
    ("customers:customers", {}),
    ("subscriptions:coupons", {}),
    ("subscriptions:plans", {}),
    ("reports:reports", {}),
    ("api_settings", {}),
    ("setting:users_list", {}),
    ("setting:statuses_list", {}),
]


class Audit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = 0
        self.captions = 0
        self.th = []
        self.inputs = []
        self.label_for = set()
        self.in_table = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self.tables += 1
            self.in_table = True
        elif tag == "caption":
            self.captions += 1
        elif tag == "th":
            self.th.append(a)
        elif tag == "label" and a.get("for"):
            self.label_for.add(a["for"])
        elif tag in ("input", "select", "textarea"):
            self.inputs.append((tag, a))


def audit(html):
    p = Audit()
    p.feed(html)
    return p


def _url(name, kw, invoice):
    kw = {k: (invoice.id if v == "INV" else v) for k, v in kw.items()}
    return reverse(name, kwargs=kw)


@pytest.mark.parametrize("lang", ["ar", "en"])
@pytest.mark.parametrize("name,kw", SCREENS)
def test_tables_have_scope_and_caption(client, data_a, org_a, lang, name, kw):
    client.force_login(org_a.owner_user)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
    r = client.get(_url(name, kw, data_a[3]))
    assert r.status_code == 200
    a = audit(r.content.decode())
    assert a.tables == a.captions
    for th in a.th:
        assert th.get("scope") in ("col", "row")


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_invoice_list_money_is_isolated_and_aligned(client, data_a, org_a, lang):
    client.force_login(org_a.owner_user)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = lang
    html = client.get(reverse("billing:billing")).content.decode()
    assert re.search(r'class="[^"]*tabular-nums[^"]*"><bdi dir="ltr">10\.00', html)
    assert 'dir="ltr">' in html and "text-end" in html
    assert re.search(r'<bdi dir="ltr">[^<]*</bdi></a>', html)  # invoice number


@pytest.mark.parametrize("template", ["login", "register", "forgot_password", "reset_password",
                                      "two_factor_challenge", "verify_code"])
@pytest.mark.parametrize("lang", ["ar", "en"])
def test_auth_inputs_have_labels(rf, lang, template):
    from django.template.loader import render_to_string
    from django.utils import translation

    with translation.override(lang):
        html = render_to_string(f"{template}.html", {}, request=rf.get("/"))
    a = audit(html)
    assert a.inputs
    for tag, at in a.inputs:
        if at.get("type") == "hidden":
            continue
        assert at.get("aria-label") or at.get("id") in a.label_for, (template, at)
