from django.urls import path

from . import views

urlpatterns = [
    path("", views.security_view, name="security"),
    path("2fa/start/", views.enroll_start, name="security_2fa_start"),
    path("2fa/confirm/", views.enroll_confirm, name="security_2fa_confirm"),
    path("2fa/disable/", views.disable, name="security_2fa_disable"),
    path("sessions/<int:session_id>/revoke/", views.session_revoke, name="security_session_revoke"),
    path("sessions/revoke-others/", views.sessions_revoke_others, name="security_sessions_revoke_others"),
]
