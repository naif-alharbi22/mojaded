"""TOTP (RFC 6238) two-factor authentication, recovery codes and session tracking.

Business rules live here; views call these functions.
"""
import base64
import hashlib
import hmac
import io
import secrets
import struct
import time
import uuid
from datetime import timedelta
from urllib.parse import quote

import segno
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone

from accounts import throttle
from accounts.models import RecoveryCode, TwoFactorDevice, UserSession
from activity.models import ActivityLog
from activity.services import ActivityLogService

TOTP_PERIOD = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1  # accept +/- one step for clock drift
RECOVERY_CODE_COUNT = 8
CHALLENGE_LIMIT, CHALLENGE_WINDOW = 5, 15 * 60
ISSUER = "Mujaddid"


# ── secret encryption ───────────────────────────────────────────────

def _keys():
    base = hashlib.sha256(f"2fa-secret:{settings.SECRET_KEY}".encode()).digest()
    enc = hmac.new(base, b"enc", hashlib.sha256).digest()
    mac = hmac.new(base, b"mac", hashlib.sha256).digest()
    return enc, mac


def _keystream(key, nonce, length):
    out = b""
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        counter += 1
    return out[:length]


def encrypt_secret(secret):
    """Encrypt-then-MAC with a stdlib HMAC-SHA256 stream (no extra dependency)."""
    enc, mac = _keys()
    data = secret.encode()
    nonce = secrets.token_bytes(16)
    ct = bytes(x ^ y for x, y in zip(data, _keystream(enc, nonce, len(data))))
    tag = hmac.new(mac, nonce + ct, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + ct + tag).decode()


def decrypt_secret(token):
    try:
        raw = base64.urlsafe_b64decode(token.encode())
    except (ValueError, TypeError):
        return None
    if len(raw) < 48:
        return None
    nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
    enc, mac = _keys()
    if not hmac.compare_digest(tag, hmac.new(mac, nonce + ct, hashlib.sha256).digest()):
        return None
    data = bytes(x ^ y for x, y in zip(ct, _keystream(enc, nonce, len(ct))))
    return data.decode()


# ── TOTP ─────────────────────────────────────────────────────────────

def generate_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret, counter):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10 ** TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_now(secret, at=None):
    return _hotp(secret, int((at if at is not None else time.time()) // TOTP_PERIOD))


def verify_totp(secret, code, last_used_step=0, at=None):
    """Return the matched time step, or None. Steps <= last_used_step are rejected (replay)."""
    code = (code or "").strip().replace(" ", "")
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return None
    step_now = int((at if at is not None else time.time()) // TOTP_PERIOD)
    for step in range(step_now - TOTP_WINDOW, step_now + TOTP_WINDOW + 1):
        if step > last_used_step and hmac.compare_digest(_hotp(secret, step), code):
            return step
    return None


def provisioning_uri(user, secret):
    label = quote(f"{ISSUER}:{user.username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(ISSUER)}"


def qr_svg(data):
    buf = io.BytesIO()
    segno.make(data, error="m").save(buf, kind="svg", scale=5, border=2, xmldecl=False, svgns=True)
    return buf.getvalue().decode()


# ── security-event logging ───────────────────────────────────────────

def log_event(user, event, request=None, **extra):
    """Write a security event to the activity log (users without an organization have no log)."""
    org = getattr(user, "organization", None)
    if org is None:
        return None
    return ActivityLogService.log(
        org_id=uuid.UUID(int=org.pk),
        action=ActivityLog.Action.SECURITY,
        entity_type=ActivityLog.EntityType.USER,
        entity_id=uuid.UUID(int=user.pk),
        user=user,
        ip_address=throttle.client_ip(request) if request is not None else None,
        metadata={"event": event, "username": user.username, **extra},
    )


# ── state helpers ────────────────────────────────────────────────────

def has_2fa(user):
    return TwoFactorDevice.objects.filter(user=user, confirmed=True).exists()


def user_is_admin(user):
    org = getattr(user, "organization", None)
    if org is None:
        return False
    if org.owner_id == user.pk:
        return True
    role = getattr(user, "role", None)
    return bool(role and role.is_system and role.slug == "admin")


def must_enroll(user):
    """Org requires 2FA for admins and this admin has not enrolled yet."""
    org = getattr(user, "organization", None)
    return bool(org and org.require_2fa_for_admins and user_is_admin(user) and not has_2fa(user))


# ── enrollment ───────────────────────────────────────────────────────

def begin_enrollment(user):
    """Create (or replace) an unconfirmed device and return the plaintext secret."""
    if has_2fa(user):
        raise ValueError("2FA already enabled")
    secret = generate_secret()
    TwoFactorDevice.objects.update_or_create(
        user=user, defaults={"secret_encrypted": encrypt_secret(secret), "confirmed": False,
                             "last_used_step": 0, "confirmed_at": None},
    )
    return secret


def pending_secret(user):
    device = TwoFactorDevice.objects.filter(user=user, confirmed=False).first()
    return decrypt_secret(device.secret_encrypted) if device else None


def _new_recovery_codes(user):
    RecoveryCode.objects.filter(user=user).delete()
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = secrets.token_hex(5)  # 10 hex chars
        codes.append(f"{raw[:5]}-{raw[5:]}")
    RecoveryCode.objects.bulk_create(
        [RecoveryCode(user=user, code_hash=RecoveryCode.hash_code(c)) for c in codes]
    )
    return codes


def confirm_enrollment(user, code, request=None):
    """Verify first code; on success enable 2FA and return the plaintext recovery codes (else None)."""
    with transaction.atomic():
        device = TwoFactorDevice.objects.select_for_update().filter(user=user, confirmed=False).first()
        if device is None:
            return None
        secret = decrypt_secret(device.secret_encrypted)
        step = verify_totp(secret, code) if secret else None
        if step is None:
            return None
        device.confirmed = True
        device.confirmed_at = timezone.now()
        device.last_used_step = step
        device.save()
        codes = _new_recovery_codes(user)
        log_event(user, "2fa_enabled", request)
    return codes


# ── challenge / verification ─────────────────────────────────────────

def _check_second_factor(user, code):
    """Consume a TOTP code or a recovery code. Returns 'totp', 'recovery' or None."""
    with transaction.atomic():
        device = TwoFactorDevice.objects.select_for_update().filter(user=user, confirmed=True).first()
        if device is None:
            return None
        raw = (code or "").strip()
        secret = decrypt_secret(device.secret_encrypted)
        step = verify_totp(secret, raw, device.last_used_step) if secret else None
        if step is not None:
            device.last_used_step = step
            device.save(update_fields=["last_used_step"])
            return "totp"
        rc = RecoveryCode.objects.select_for_update().filter(
            user=user, code_hash=RecoveryCode.hash_code(raw), used_at__isnull=True
        ).first()
        if rc is not None and len(raw.replace("-", "")) == 10:
            rc.used_at = timezone.now()
            rc.save(update_fields=["used_at"])
            return "recovery"
    return None


def _throttle_keys(user, request):
    ip = throttle.client_ip(request)
    return f"2fa:{user.pk}", f"2fa-ip:{ip}"


def is_challenge_blocked(user, request):
    user_key, ip_key = _throttle_keys(user, request)
    return (throttle.is_blocked(user_key, CHALLENGE_LIMIT, CHALLENGE_WINDOW)
            or throttle.is_blocked(ip_key, CHALLENGE_LIMIT * 4, CHALLENGE_WINDOW))


def verify_challenge(user, code, request):
    """Throttled second-factor check. Returns (ok, blocked)."""
    if is_challenge_blocked(user, request):
        return False, True
    method = _check_second_factor(user, code)
    user_key, ip_key = _throttle_keys(user, request)
    if method is None:
        throttle.record_failure(user_key, CHALLENGE_WINDOW)
        throttle.record_failure(ip_key, CHALLENGE_WINDOW)
        log_event(user, "2fa_challenge_failed", request)
        return False, False
    throttle.reset(user_key)
    if method == "recovery":
        log_event(user, "2fa_recovery_code_used", request,
                  remaining=RecoveryCode.objects.filter(user=user, used_at__isnull=True).count())
    return True, False


def disable_2fa(user, password, code, request):
    """Disabling needs the password and a valid second factor. Returns 'ok', 'blocked' or 'invalid'."""
    if is_challenge_blocked(user, request):
        return "blocked"
    if authenticate(request, username=user.username, password=password) != user:
        user_key, ip_key = _throttle_keys(user, request)
        throttle.record_failure(user_key, CHALLENGE_WINDOW)
        throttle.record_failure(ip_key, CHALLENGE_WINDOW)
        log_event(user, "2fa_disable_failed", request)
        return "invalid"
    ok, blocked = verify_challenge(user, code, request)
    if blocked:
        return "blocked"
    if not ok:
        return "invalid"
    with transaction.atomic():
        TwoFactorDevice.objects.filter(user=user).delete()
        RecoveryCode.objects.filter(user=user).delete()
        log_event(user, "2fa_disabled", request)
    return "ok"


# ── session management ───────────────────────────────────────────────

def touch_session(request):
    """Create/refresh the UserSession row for the current authenticated session."""
    key = request.session.session_key
    if not key:
        return
    now = timezone.now()
    obj = UserSession.objects.filter(session_key=key).first()
    if obj is None:
        UserSession.objects.update_or_create(
            session_key=key,
            defaults={
                "user": request.user,
                "user_agent": request.META.get("HTTP_USER_AGENT", "")[:255],
                "ip_address": throttle.client_ip(request) if _valid_ip(throttle.client_ip(request)) else None,
                "last_seen": now,
            },
        )
    elif obj.user_id != request.user.pk:
        obj.delete()
    elif now - obj.last_seen > timedelta(minutes=1):
        obj.last_seen = now
        obj.save(update_fields=["last_seen"])


def _valid_ip(value):
    import ipaddress
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def revoke_session(user, session_id, request):
    """Revoke one of the user's own sessions (scoped to user). Returns True if revoked."""
    us = UserSession.objects.filter(user=user, pk=session_id).first()
    if us is None:
        return False
    Session.objects.filter(session_key=us.session_key).delete()
    us.delete()
    log_event(user, "session_revoked", request, session_id=session_id,
              current=(us.session_key == getattr(request.session, "session_key", None)))
    return True


def revoke_other_sessions(user, request):
    current = request.session.session_key
    others = UserSession.objects.filter(user=user).exclude(session_key=current)
    keys = list(others.values_list("session_key", flat=True))
    Session.objects.filter(session_key__in=keys).delete()
    others.delete()
    if keys:
        log_event(user, "sessions_revoked_all", request, count=len(keys))
    return len(keys)
