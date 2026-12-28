"""MOJ-126: subscriptions and invoices lists render as touch-friendly cards below md."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LISTS = ["templates/subscription/index.html", "templates/billing/index.html"]


@pytest.mark.parametrize("path", LISTS)
def test_card_cells_have_status_amount_and_actions(path):
    html = (ROOT / path).read_text()
    assert "table-cards" in html  # table at md+, stacked cards below
    for marker in ("data-primary", "data-actions", 'data-label="{% trans "Status" %}"'):
        assert marker in html
    assert "min-h-11" in html  # primary action button touch target


@pytest.mark.parametrize("path", LISTS)
def test_no_physical_direction_utilities(path):
    html = (ROOT / path).read_text()
    for bad in (" ml-", " mr-", " pl-", " pr-", " text-left", " text-right"):
        assert bad not in html


def test_css_touch_targets_and_no_hidden_columns_in_cards():
    css = (ROOT / "static/css/input.css").read_text()
    block = css.split("Responsive tables", 1)[1].split("/* ── Inputs", 1)[0]
    assert "min-height: 44px" in block and "display: flex !important" in block
    assert "dropdown-content" in block
    assert "min-h-11" in (ROOT / "static/css/output.css").read_text()


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["subscriptions:subscriptions", "billing:billing"])
def test_lists_render_cards_and_isolate_tenants(client, name):
    from django.urls import reverse

    from tests.conftest import make_data, make_org

    org_a, owner_a = make_org("m126a")
    org_b, _ = make_org("m126b")
    make_data(org_a, "alpha")
    make_data(org_b, "beta")
    client.force_login(owner_a)
    html = client.get(reverse(name)).content.decode()
    assert "table-cards" in html and "data-actions" in html and "data-primary" in html
    assert "cust-alpha" in html and "cust-beta" not in html
