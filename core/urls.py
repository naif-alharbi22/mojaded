"""
URL configuration for core project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path
from billing.views import run_renewals_endpoint
from api import manage_views as api_manage
from accounts.invite_views import accept_invite

from core.views import (
    landing_page, login_view, logout_view, register_view,
    forgot_password_view, two_factor_challenge_view, verify_code_view, reset_password_view, healthz,
)

urlpatterns = [
    path('admin/', admin.site.urls),
    path("i18n/", include("django.conf.urls.i18n")),
    path("healthz/", healthz, name="healthz"),
    path("", landing_page, name="landing"),
    path("login/", login_view, name="login"),
    path("login/2fa/", two_factor_challenge_view, name="two_factor_challenge"),
    path("security/", include("accounts.urls")),
    path("invite/<str:token>/", accept_invite, name="accept_invite"),
    path("register/", register_view, name="register"),
    path("logout/", logout_view, name="logout"),
    path("forgot-password/", forgot_password_view, name="forgot_password"),
    path("verify-code/", verify_code_view, name="verify_code"),
    path("reset-password/", reset_password_view, name="reset_password"),
    path("subscriptions/", include("subscriptions.urls")),
    path("dashboard/", include("dashboard.urls")),
    path("reports/", include("dashboard.report_urls")),
    path("billing/", include("billing.urls")),
    path("internal/run-renewals/", run_renewals_endpoint, name="run_renewals"),
    path("api/v1/", include("api.urls")),
    path("settings/api/", api_manage.api_settings, name="api_settings"),
    path("settings/api/docs/", api_manage.api_docs, name="api_docs"),
    path("settings/api/keys/new/", api_manage.key_create, name="api_key_create"),
    path("settings/api/keys/<int:key_id>/revoke/", api_manage.key_revoke, name="api_key_revoke"),
    path("settings/api/webhooks/new/", api_manage.endpoint_create, name="api_webhook_create"),
    path("settings/api/webhooks/<int:endpoint_id>/disable/", api_manage.endpoint_disable, name="api_webhook_disable"),
    path("settings/api/webhooks/<int:endpoint_id>/edit/", api_manage.endpoint_update, name="api_webhook_update"),
    path("settings/api/webhooks/<int:endpoint_id>/delete/", api_manage.endpoint_delete, name="api_webhook_delete"),
    path("internal/run-webhooks/", api_manage.run_webhooks_endpoint, name="run_webhooks"),
    path("customers/", include("customers.urls")),
    path("settings/", include("setting.urls")),
    
]
