import pytest
from django.utils import timezone

from organizations.models import Organization
from tests.conftest import make_org


@pytest.fixture
def owner_client(client, db):
    org, owner = make_org("i18n-a")
    client.force_login(owner)
    return client, org, owner


def test_default_language_is_arabic_rtl(owner_client):
    client, *_ = owner_client
    html = client.get("/dashboard/").content.decode()
    assert 'lang="ar"' in html and 'dir="rtl"' in html
    assert "تسجيل الخروج" in html


def test_switch_to_english_is_ltr_and_translated(owner_client):
    client, *_ = owner_client
    r = client.post("/i18n/setlang/", {"language": "en", "next": "/dashboard/"}, follow=True)
    html = r.content.decode()
    assert 'lang="en"' in html and 'dir="ltr"' in html
    assert "Log out" in html and "Subscriptions" in html


def test_switcher_rendered_on_login(client, db):
    html = client.get("/login/").content.decode()
    assert "/i18n/setlang/" in html


def test_accept_language_header_selects_english(client, db):
    html = client.get("/login/", HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert 'dir="ltr"' in html


def test_org_timezone_activated(owner_client):
    from django.test import RequestFactory

    from core.middleware import OrganizationTimezoneMiddleware

    _, org, owner = owner_client
    Organization.objects.filter(pk=org.pk).update(timezone="Asia/Dubai")
    owner.refresh_from_db()
    seen = {}

    def view(request):
        seen["tz"] = str(timezone.get_current_timezone())
        return None

    request = RequestFactory().get("/")
    request.user = owner
    OrganizationTimezoneMiddleware(view)(request)
    assert seen["tz"] == "Asia/Dubai"


def test_default_timezone_riyadh_and_invalid_rejected(db):
    from django.core.exceptions import ValidationError

    org, _ = make_org("i18n-b")
    assert org.timezone == "Asia/Riyadh"
    org.timezone = "Nope/Nowhere"
    with pytest.raises(ValidationError):
        org.full_clean()


def test_org_timezone_is_per_tenant(db):
    a, _ = make_org("i18n-c")
    b, _ = make_org("i18n-d")
    Organization.objects.filter(pk=a.pk).update(timezone="UTC")
    a.refresh_from_db(); b.refresh_from_db()
    assert (a.timezone, b.timezone) == ("UTC", "Asia/Riyadh")
