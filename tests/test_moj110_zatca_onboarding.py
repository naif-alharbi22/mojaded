import base64
import datetime
import logging

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from activity.models import ActivityLog
from billing import zatca_onboarding as zo
from billing.models import ZatcaCredential, ZatcaSubmission
from billing.services import record_issued
from billing.zatca_submit import attempt_submission, get_client, process_due

pytestmark = pytest.mark.django_db


def _cert_token(days=365):
    key = ec.generate_private_key(ec.SECP256K1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=days)).sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    return base64.b64encode(pem).decode()


class FakeGateway:
    def __init__(self, days=365, fail=False):
        self.calls, self.days, self.fail = [], days, fail

    def __call__(self, url, payload, headers):
        self.calls.append((url, payload, headers))
        if self.fail:
            return 400, {"message": "Invalid OTP"}
        if url.endswith("/compliance"):
            return 200, {"requestID": "123", "binarySecurityToken": "COMPTOKEN", "secret": "COMPSECRET"}
        if url.endswith("/compliance/invoices"):
            return 200, {"validationResults": {}}
        return 200, {"binarySecurityToken": _cert_token(self.days), "secret": "PRODSECRET"}


def _onboard(org, user=None, gw=None):
    gw = gw or FakeGateway()
    zo.generate_csr(org, user)
    zo.request_compliance_csid(org, "123456", user, post=gw)
    return gw


def _with_doc(org):
    from .test_moj69_zatca_submission import _issued as issued
    return issued(org)


def test_csr_generated_valid_and_key_encrypted(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    cred = zo.generate_csr(org_a)
    csr = x509.load_pem_x509_csr(cred.csr_pem.encode())
    assert csr.is_signature_valid
    assert cred.status == "csr_ready"
    assert "PRIVATE KEY" not in cred.private_key_enc
    assert "PRIVATE KEY" in zo.decrypt(cred.private_key_enc)


def test_csr_requires_vat_number(org_a):
    org_a.vat_number = ""
    org_a.save()
    with pytest.raises(zo.OnboardingError):
        zo.generate_csr(org_a)


def test_full_onboarding_flow_and_encryption(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    _with_doc(org_a)
    gw = _onboard(org_a, org_a.owner_user)
    cred = ZatcaCredential.objects.get(organization=org_a)
    assert gw.calls[0][2]["OTP"] == "123456" and cred.status == "compliance"
    assert "COMPSECRET" not in cred.compliance_secret_enc
    zo.run_compliance_check(org_a, post=gw)
    zo.request_production_csid(org_a, post=gw)
    cred.refresh_from_db()
    assert cred.status == "active" and cred.expires_at and cred.production_csid
    assert "PRODSECRET" not in cred.production_secret_enc
    assert zo.decrypt(cred.production_secret_enc) == "PRODSECRET"
    assert "Basic" in gw.calls[-1][2]["Authorization"]


def test_otp_validation_and_gateway_error(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    zo.generate_csr(org_a)
    with pytest.raises(zo.OnboardingError):
        zo.request_compliance_csid(org_a, "abc", post=FakeGateway())
    with pytest.raises(zo.OnboardingError, match="Invalid OTP"):
        zo.request_compliance_csid(org_a, "123456", post=FakeGateway(fail=True))
    assert get_client(org_a) is None


def test_steps_are_ordered(org_a):
    with pytest.raises(zo.OnboardingError):
        zo.request_compliance_csid(org_a, "123456", post=FakeGateway())
    with pytest.raises(zo.OnboardingError):
        zo.request_production_csid(org_a, post=FakeGateway())


def test_submission_uses_org_credentials(org_a, org_b):
    org_a.vat_number = "300000000000003"
    org_a.save()
    _with_doc(org_a)
    gw = _onboard(org_a)
    zo.run_compliance_check(org_a, post=gw)
    zo.request_production_csid(org_a, post=gw)
    client = get_client(org_a)
    assert client.csid and client.secret == "PRODSECRET"
    assert get_client(org_b) is None  # other tenant has nothing


def test_org_without_credentials_skipped_with_status(org_a):
    inv = _with_doc(org_a)
    sub = inv.zatca_document.submission
    sub = attempt_submission(sub)
    assert sub.attempts == 0 and sub.status == "pending"
    assert "onboarding" in sub.last_error
    assert process_due()["skipped_not_onboarded"] >= 1


def test_expired_credential_not_used_and_warning(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    _with_doc(org_a)
    gw = FakeGateway(days=10)
    zo.generate_csr(org_a)
    zo.request_compliance_csid(org_a, "123456", post=gw)
    zo.run_compliance_check(org_a, post=gw)
    cred = zo.request_production_csid(org_a, post=gw)
    assert zo.expiry_state(cred) == "expiring" and get_client(org_a) is not None
    cred.expires_at = timezone.now() - datetime.timedelta(days=1)
    cred.save()
    assert zo.expiry_state(cred) == "expired" and get_client(org_a) is None


def test_environment_switch_resets_credentials(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    zo.generate_csr(org_a)
    cred = zo.set_environment(org_a, "production")
    assert cred.environment == "production" and cred.status == "new" and not cred.private_key_enc
    assert zo.base_url("production").endswith("/core")
    with pytest.raises(zo.OnboardingError):
        zo.set_environment(org_a, "nope")


def test_activity_logged_without_secrets(org_a):
    org_a.vat_number = "300000000000003"
    org_a.save()
    _onboard(org_a, org_a.owner_user)
    logs = ActivityLog.objects.filter(org_id=org_a.pk, metadata__setting="zatca_onboarding")
    assert logs.count() == 2
    dump = " ".join(str(l.metadata) for l in logs)
    assert "COMPSECRET" not in dump and "PRIVATE" not in dump and "COMPTOKEN" not in dump
    assert logs.last().user_id == org_a.owner_user.pk
    assert logs.filter(metadata__before__status="csr_ready", metadata__after__status="compliance").exists()


def test_secrets_not_logged_or_shown(org_a, client, caplog):
    org_a.vat_number = "300000000000003"
    org_a.save()
    with caplog.at_level(logging.DEBUG):
        _onboard(org_a)
    assert "COMPSECRET" not in caplog.text
    client.force_login(org_a.owner_user)
    page = client.get(reverse("setting:view_settings")).content.decode()
    assert 'data-zatca-status="compliance"' in page
    assert "COMPSECRET" not in page and "COMPTOKEN" not in page and "PRIVATE KEY" not in page
    cred = ZatcaCredential.objects.get(organization=org_a)
    assert cred.private_key_enc not in page and cred.compliance_secret_enc not in page


def test_ui_flow_and_permissions(org_a, client):
    org_a.vat_number = "300000000000003"
    org_a.save()
    client.force_login(org_a.owner_user)
    r = client.post(reverse("setting:zatca_step", args=["csr"]), HTTP_HX_REQUEST="true")
    assert r.status_code == 200 and 'data-zatca-status="csr_ready"' in r.content.decode()
    r = client.post(reverse("setting:zatca_step", args=["compliance"]), {"otp": "12"})
    assert b'role="alert"' in r.content
    assert client.post(reverse("setting:zatca_step", args=["bogus"])).status_code == 404


def test_viewer_cannot_onboard(org_a, viewer_client):
    r = viewer_client.post(reverse("setting:zatca_step", args=["csr"]))
    assert b'data-zatca-status' not in r.content
    assert not ZatcaCredential.objects.filter(organization=org_a, status="csr_ready").exists()


def test_arabic_ui(org_a, client):
    client.force_login(org_a.owner_user)
    page = client.get(reverse("setting:view_settings"), HTTP_ACCEPT_LANGUAGE="ar").content.decode()
    assert 'id="zatca-card"' in page


def test_tenant_isolation_ui(org_a, org_b, client):
    org_b.vat_number = "300000000000003"
    org_b.save()
    zo.generate_csr(org_b)
    client.force_login(org_a.owner_user)
    page = client.get(reverse("setting:view_settings")).content.decode()
    assert 'data-zatca-status="new"' in page
    assert ZatcaCredential.objects.for_org(org_a).count() == 1
    assert ZatcaCredential.objects.get(organization=org_b).status == "csr_ready"


def test_management_command(org_a, capsys, monkeypatch):
    org_a.vat_number = "300000000000003"
    org_a.save()
    call_command("zatca_onboard", org_a.slug, "--step", "csr")
    assert "csr_ready" in capsys.readouterr().out
    monkeypatch.setattr(zo, "_http_post", FakeGateway())
    call_command("zatca_onboard", org_a.slug, "--step", "compliance", "--otp", "123456")
    assert ZatcaCredential.objects.get(organization=org_a).status == "compliance"
    call_command("submit_zatca")
