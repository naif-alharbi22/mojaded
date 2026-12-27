"""Per-tenant ZATCA onboarding: CSR, compliance CSID, compliance check, production CSID.

Business logic lives here; views and the management command only call it.
Secrets (private key, CSID secrets) are encrypted at rest with a Fernet key derived
from SECRET_KEY, are never logged, and are never part of any activity-log metadata.
"""
import base64
import hashlib
import json
import logging
import urllib.error
import urllib.request
from datetime import timedelta

from cryptography import x509
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID, ObjectIdentifier
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing.models import ZatcaCredential, ZatcaDocument

logger = logging.getLogger(__name__)

SANDBOX_BASE = "https://gw-fatoora.zatca.gov.sa/e-invoicing/developer-portal"
PRODUCTION_BASE = "https://gw-fatoora.zatca.gov.sa/e-invoicing/core"
EXPIRY_WARNING_DAYS = 30
_TEMPLATE_OID = ObjectIdentifier("1.3.6.1.4.1.311.20.2")


class OnboardingError(Exception):
    """User-facing onboarding failure (message is safe to show; never contains secrets)."""


def base_url(environment):
    override = getattr(settings, "ZATCA_API_BASE", "")
    if override:
        return override.rstrip("/")
    return PRODUCTION_BASE if environment == ZatcaCredential.PRODUCTION else SANDBOX_BASE


# ── encryption ───────────────────────────────────────────────────────

def _fernet():
    key = base64.urlsafe_b64encode(hashlib.sha256(f"zatca-credentials:{settings.SECRET_KEY}".encode()).digest())
    return Fernet(key)


def encrypt(value):
    return _fernet().encrypt(value.encode()).decode() if value else ""


def decrypt(token):
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


# ── helpers ──────────────────────────────────────────────────────────

def get_credential(org):
    cred, _created = ZatcaCredential.objects.get_or_create(organization=org)
    return cred


def _log(org, user, action, cred, before, outcome="ok", error=""):
    """Activity log entry. Metadata holds statuses only, never key material."""
    ActivityLogService.log(
        org_id=org.pk, action=action, entity_type=ActivityLog.EntityType.REPORT,
        entity_id=org.pk, user=user,
        metadata={"setting": "zatca_onboarding", "outcome": outcome, "error": error[:300],
                  "before": before, "after": _snapshot(cred)})


def _snapshot(cred):
    return {"environment": cred.environment, "status": cred.status,
            "expires_at": cred.expires_at.isoformat() if cred.expires_at else None}


def _cert_expiry(binary_security_token):
    """notAfter of the certificate inside a CSID (base64 of base64 DER/PEM body)."""
    try:
        inner = base64.b64decode(binary_security_token)
        if b"BEGIN CERTIFICATE" not in inner:
            inner = b"-----BEGIN CERTIFICATE-----\n" + inner + b"\n-----END CERTIFICATE-----\n"
        return x509.load_pem_x509_certificate(inner).not_valid_after_utc
    except Exception:
        return None


# ── CSR ──────────────────────────────────────────────────────────────

def generate_csr(org, user=None):
    """Generate a secp256k1 key and CSR for the org. Replaces any earlier unfinished attempt."""
    if not org.vat_number:
        raise OnboardingError(_("Set the organization's VAT number before onboarding."))
    cred = get_credential(org)
    before = _snapshot(cred)
    key = ec.generate_private_key(ec.SECP256K1())
    env_tpl = "PREZATCA-Code-Signing" if cred.environment == ZatcaCredential.SANDBOX else "ZATCA-Code-Signing"
    serial = f"1-Mujaddid|2-{org.pk}|3-{org.pk}"
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, (org.slug or str(org.pk))[:60]),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, (org.seller_name or org.name)[:60]),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, (org.seller_name or org.name)[:60]),
        x509.NameAttribute(NameOID.COUNTRY_NAME, "SA"),
    ])
    san = x509.SubjectAlternativeName([x509.DirectoryName(x509.Name([
        x509.NameAttribute(NameOID.SERIAL_NUMBER, serial),
        x509.NameAttribute(ObjectIdentifier("0.9.2342.19200300.100.1.1"), org.vat_number),
        x509.NameAttribute(NameOID.TITLE, "1100"),
        x509.NameAttribute(NameOID.BUSINESS_CATEGORY, "Subscriptions"),
    ]))])
    csr = (x509.CertificateSigningRequestBuilder().subject_name(name)
           .add_extension(x509.UnrecognizedExtension(_TEMPLATE_OID, env_tpl.encode()), critical=False)
           .add_extension(san, critical=False)
           .sign(key, hashes.SHA256()))
    pem_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    with transaction.atomic():
        cred.private_key_enc = encrypt(pem_key)
        cred.csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode()
        cred.status = ZatcaCredential.CSR_READY
        cred.compliance_csid = cred.compliance_secret_enc = cred.compliance_request_id = ""
        cred.production_csid = cred.production_secret_enc = ""
        cred.expires_at = cred.onboarded_at = cred.compliance_checked_at = None
        cred.save()
        _log(org, user, ActivityLog.Action.CREATED, cred, before)
    return cred


# ── ZATCA gateway ────────────────────────────────────────────────────

def _http_post(url, payload, headers):
    """POST JSON; returns (status, dict). Network errors raise OnboardingError."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Accept-Version": "V2", "Accept-Language": "en", **headers})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (configured https API)
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise OnboardingError(_("Could not reach ZATCA. Try again later.")) from exc
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {}


def _basic(csid, secret):
    return "Basic " + base64.b64encode(f"{csid}:{secret}".encode()).decode()


def _fail(org, user, cred, before, action, status, data):
    msgs = [m.get("message", "") for m in (data.get("errors") or [])] if isinstance(data.get("errors"), list) else []
    msg = data.get("message") or "; ".join(msgs) or f"HTTP {status}"
    _log(org, user, action, cred, before, outcome="failed", error=str(msg))
    raise OnboardingError(_("ZATCA rejected the request: %(msg)s") % {"msg": msg})


def request_compliance_csid(org, otp, user=None, post=None):
    """Exchange the CSR + OTP for a compliance CSID."""
    post = post or _http_post
    cred = get_credential(org)
    if cred.status == ZatcaCredential.NEW or not cred.csr_pem:
        raise OnboardingError(_("Generate the CSR first."))
    otp = (otp or "").strip()
    if not otp.isdigit() or len(otp) != 6:
        raise OnboardingError(_("Enter the 6-digit OTP from the Fatoora portal."))
    before = _snapshot(cred)
    url = base_url(cred.environment) + "/compliance"
    status, data = post(url, {"csr": base64.b64encode(cred.csr_pem.encode()).decode()}, {"OTP": otp})
    if not (200 <= status < 300) or not data.get("binarySecurityToken"):
        _fail(org, user, cred, before, ActivityLog.Action.UPDATED, status, data)
    cred.compliance_csid = data["binarySecurityToken"]
    cred.compliance_secret_enc = encrypt(data.get("secret", ""))
    cred.compliance_request_id = str(data.get("requestID", ""))
    cred.status = ZatcaCredential.COMPLIANCE
    cred.save()
    _log(org, user, ActivityLog.Action.UPDATED, cred, before)
    return cred


def run_compliance_check(org, user=None, post=None):
    """Submit the org's latest issued document to the compliance endpoint."""
    post = post or _http_post
    cred = get_credential(org)
    if cred.status not in (ZatcaCredential.COMPLIANCE, ZatcaCredential.ACTIVE) or not cred.compliance_csid:
        raise OnboardingError(_("Request the compliance CSID first."))
    doc = ZatcaDocument.objects.for_org(org).order_by("-icv").first()
    if doc is None:
        raise OnboardingError(_("Issue at least one invoice to run the compliance check."))
    before = _snapshot(cred)
    url = base_url(cred.environment) + "/compliance/invoices"
    status, data = post(url, {"invoiceHash": doc.document_hash, "uuid": str(doc.uuid),
                              "invoice": base64.b64encode(doc.xml.encode()).decode()},
                        {"Authorization": _basic(cred.compliance_csid, decrypt(cred.compliance_secret_enc))})
    if not (200 <= status < 300):
        _fail(org, user, cred, before, ActivityLog.Action.UPDATED, status, data)
    cred.compliance_checked_at = timezone.now()
    cred.save(update_fields=["compliance_checked_at", "updated_at"])
    _log(org, user, ActivityLog.Action.UPDATED, cred, before)
    return cred


def request_production_csid(org, user=None, post=None):
    """Exchange the compliance request id for the production CSID."""
    post = post or _http_post
    cred = get_credential(org)
    if cred.status != ZatcaCredential.COMPLIANCE or not cred.compliance_checked_at:
        raise OnboardingError(_("Pass the compliance check first."))
    before = _snapshot(cred)
    url = base_url(cred.environment) + "/production/csids"
    status, data = post(url, {"compliance_request_id": cred.compliance_request_id},
                        {"Authorization": _basic(cred.compliance_csid, decrypt(cred.compliance_secret_enc))})
    if not (200 <= status < 300) or not data.get("binarySecurityToken"):
        _fail(org, user, cred, before, ActivityLog.Action.UPDATED, status, data)
    cred.production_csid = data["binarySecurityToken"]
    cred.production_secret_enc = encrypt(data.get("secret", ""))
    cred.expires_at = _cert_expiry(cred.production_csid)
    cred.status, cred.onboarded_at = ZatcaCredential.ACTIVE, timezone.now()
    cred.save()
    _log(org, user, ActivityLog.Action.UPDATED, cred, before)
    return cred


def set_environment(org, environment, user=None):
    """Switch sandbox/production. Credentials belong to one environment, so onboarding restarts."""
    if environment not in (ZatcaCredential.SANDBOX, ZatcaCredential.PRODUCTION):
        raise OnboardingError(_("Unknown environment."))
    cred = get_credential(org)
    if cred.environment == environment:
        return cred
    before = _snapshot(cred)
    cred.environment, cred.status = environment, ZatcaCredential.NEW
    cred.private_key_enc = cred.csr_pem = ""
    cred.compliance_csid = cred.compliance_secret_enc = cred.compliance_request_id = ""
    cred.production_csid = cred.production_secret_enc = ""
    cred.expires_at = cred.onboarded_at = cred.compliance_checked_at = None
    cred.save()
    _log(org, user, ActivityLog.Action.UPDATED, cred, before)
    return cred


# ── expiry ───────────────────────────────────────────────────────────

def expiry_state(cred, now=None):
    """'' (fine / unknown), 'expiring' (within 30 days) or 'expired'."""
    if cred is None or cred.status != ZatcaCredential.ACTIVE or not cred.expires_at:
        return ""
    now = now or timezone.now()
    if cred.expires_at <= now:
        return "expired"
    return "expiring" if cred.expires_at - now <= timedelta(days=EXPIRY_WARNING_DAYS) else ""


def usable_credential(org):
    """The org's active, unexpired credential or None."""
    cred = ZatcaCredential.objects.for_org(org).first()
    if cred is None or cred.status != ZatcaCredential.ACTIVE or not cred.production_csid:
        return None
    if expiry_state(cred) == "expired":
        return None
    return cred
