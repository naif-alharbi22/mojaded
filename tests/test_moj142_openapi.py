import pytest
from django.urls import get_resolver, reverse
from openapi_spec_validator import validate

from api import keys
from api.openapi import OPERATIONS, build_schema


def _api_routes():
    names = set()
    for p in get_resolver().url_patterns:
        if getattr(p, "namespace", None) == "api":
            names = {sub.name for sub in p.url_patterns if sub.name}
    return names - {"openapi"}


def test_schema_is_valid_openapi():
    validate(build_schema())


def test_every_route_is_documented():
    routes = _api_routes()
    assert routes, "api routes not found"
    assert routes == set(OPERATIONS), f"undocumented: {routes - set(OPERATIONS)}, stale: {set(OPERATIONS) - routes}"


def test_every_operation_has_scope_and_responses():
    for path, ops in build_schema()["paths"].items():
        for method, op in ops.items():
            assert op["x-scope"] == ("write" if method == "post" else "read"), (path, method)
            assert "200" in op["responses"] or "201" in op["responses"]
            assert "401" in op["responses"] and "429" in op["responses"]


def test_post_methods_match_views():
    posts = {p for p, ops in build_schema()["paths"].items() if "post" in ops}
    assert posts == {"/api/v1/customers/", "/api/v1/subscriptions/", "/api/v1/usage/",
                     "/api/v1/subscriptions/{id}/cancel/"}


def test_schema_public_and_has_no_tenant_data(client, org_a, data_a):
    _, raw = keys.create_key(org_a, "secret-key-name", org_a.owner_user)
    r = client.get(reverse("api:openapi"))
    assert r.status_code == 200 and r["Content-Type"].startswith("application/json")
    text = r.content.decode()
    for needle in (raw, "secret-key-name", org_a.name, "cust-a", "org-a", "plan-a"):
        assert needle not in text
    assert client.post(reverse("api:openapi")).status_code == 405


def test_docs_requires_login(client):
    assert client.get(reverse("api_docs")).status_code in (302, 401, 403)


@pytest.mark.parametrize("lang,marker,rtl", [("en", "Idempotency", False), ("ar", "منع التكرار", True)])
def test_docs_render_en_ar(client, org_a, lang, marker, rtl):
    client.force_login(org_a.owner_user)
    client.cookies["django_language"] = lang
    r = client.get(reverse("api_docs"))
    assert r.status_code == 200
    html = r.content.decode()
    assert marker in html
    for needle in ("X-RateLimit-Remaining", "Idempotency-Key", "/api/v1/subscriptions/{id}/cancel/",
                   "insufficient_scope", "curl"):
        assert needle in html
    assert ('<html lang="ar" dir="rtl"' in html) == rtl
