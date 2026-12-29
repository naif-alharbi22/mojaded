"""Settings page for tenant email templates and sender branding (MOJ-134)."""
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.shortcuts import render
from django.utils import translation
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from accounts.permissions import require_permission
from activity.models import ActivityLog
from activity.services import ActivityLogService
from billing import emailing
from billing.models import EmailTemplate

SUBJECT_MAX, BODY_MAX = 200, 5000


def _log(request, **meta):
    org = request.organization
    ActivityLogService.log(
        org_id=org.pk, action=ActivityLog.Action.UPDATED, entity_type=ActivityLog.EntityType.REPORT,
        entity_id=org.pk, user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
        metadata={"setting": "email_templates", **meta},
    )


def _preview(org, key, lang, subject, body):
    values = {**emailing.SAMPLE, "brand_name": emailing.brand_name(org)}
    subj, text, inner = emailing.render(subject, body, values)
    return {"subject": subj, "html": emailing.wrap_html(org, lang, inner), "rtl": lang == "ar"}


@require_permission("settings.edit")
@require_http_methods(["GET", "POST"])
def email_templates(request):
    org = request.organization
    data = request.POST if request.method == "POST" else request.GET
    key = data.get("key") if data.get("key") in emailing.KEYS else emailing.KEYS[0]
    lang = data.get("language") if data.get("language") in emailing.LANGS else "ar"
    action = data.get("action", "") if request.method == "POST" else ""
    subject, body, is_custom = emailing.effective(org, key, lang)
    notice, error, brand_error = "", "", ""

    if action in ("save", "preview", "test"):
        subject, body = data.get("subject", "").strip(), data.get("body", "").replace("\r\n", "\n").strip()
        try:
            if not subject or not body:
                raise ValidationError(_("Subject and body are required"))
            if len(subject) > SUBJECT_MAX or len(body) > BODY_MAX:
                raise ValidationError(_("Subject or body is too long"))
            try:
                emailing.validate(key, subject, body)
            except emailing.TemplateError as exc:
                raise ValidationError(_("Unknown or unsupported placeholder: %(name)s") % {"name": str(exc)})
        except ValidationError as exc:
            error = exc.messages[0]
    if action == "save" and not error:
        row = emailing.get_template(org, key, lang)
        before = {"subject": row.subject, "body": row.body} if row else None
        EmailTemplate.objects.update_or_create(
            organization=org, key=key, language=lang, defaults={"subject": subject, "body": body})
        is_custom = True
        _log(request, template=key, language=lang, before=before, after={"subject": subject, "body": body})
        notice = _("Template saved")
    elif action == "reset":
        row = emailing.get_template(org, key, lang)
        if row:
            _log(request, template=key, language=lang, before={"subject": row.subject, "body": row.body},
                 after=None, reset=True)
            row.delete()
        subject, body, is_custom = emailing.effective(org, key, lang)
        notice = _("Template reset to the default")
    elif action == "test" and not error:
        to = (request.user.email or "").strip()
        if not to:
            error = _("Your account has no email address")
        else:
            pv = _preview(org, key, lang, subject, body)
            try:
                emailing.deliver(org, "[Test] " + pv["subject"],
                                 emailing.render(subject, body, {**emailing.SAMPLE, "brand_name": emailing.brand_name(org)})[1],
                                 [to], pv["html"])
            except Exception:
                error = _("Could not send the test email")
            else:
                _log(request, template=key, language=lang, test_send_to=to)
                notice = _("Test email sent to %(email)s") % {"email": to}
    elif action == "branding":
        name = " ".join(data.get("email_brand_name", "").split())[:100]
        reply = data.get("email_reply_to", "").strip()
        try:
            if reply:
                validate_email(reply)
        except ValidationError:
            brand_error = _("Enter a valid reply-to email address")
        else:
            before = {"email_brand_name": org.email_brand_name, "email_reply_to": org.email_reply_to}
            org.email_brand_name, org.email_reply_to = name, reply
            org.save(update_fields=["email_brand_name", "email_reply_to"])
            _log(request, before=before, after={"email_brand_name": name, "email_reply_to": reply})
            notice = _("Branding saved")

    try:
        emailing.validate(key, subject, body)
        preview = _preview(org, key, lang, subject, body)
    except emailing.TemplateError:
        preview = None
    with translation.override(translation.get_language()):
        templates = [{"key": k, "label": _(emailing.LABELS[k])} for k in emailing.KEYS]
    return render(request, "setting/email_templates.html", {
        "organization": org, "templates": templates, "key": key, "language": lang,
        "subject": subject, "body": body, "is_custom": is_custom, "variables": emailing.VARIABLES[key],
        "preview": preview, "notice": notice, "error": error, "brand_error": brand_error,
        "email_brand_name": org.email_brand_name, "email_reply_to": org.email_reply_to,
    })
