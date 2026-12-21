import re

import pytest
from django.test import Client
from django.urls import reverse

from common.testing import make_org

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_sidebar_not_hidden_on_desktop(lang):
    """MOJ-59: ltr:/rtl: variants out-rank lg: utilities, so never put a
    translate on the sidebar via them; off-canvas is scoped to <lg in plain CSS."""
    _, owner = make_org("sb" + lang)
    c = Client()
    c.force_login(owner)
    html = c.get(reverse("dashboard:dashboard"), HTTP_ACCEPT_LANGUAGE=lang).content.decode()
    tag = re.search(r'<aside id="sidebar" class="([^"]*)"', html).group(1)
    assert "lg:sticky" in tag
    assert "translate" not in tag
    assert "@media (max-width: 1023.98px)" in html
    assert '[dir="rtl"] #sidebar:not(.open)' in html
