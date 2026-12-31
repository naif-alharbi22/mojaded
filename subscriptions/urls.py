from django.urls import path
from . import views, import_views
app_name = "subscriptions"

urlpatterns = [
    path("account-inactive/", views.account_inactive, name="account_inactive"),
    path("" , views.subscriptions, name="subscriptions"),
    path("import/", import_views.import_subscriptions, name="import"),
    path("import/errors.csv", import_views.import_error_report, name="import_errors"),
    path("import/template.csv", import_views.import_template, name="import_template"),
    path("export/<str:kind>.csv", import_views.export_data, name="export"),
    path("new-subscriptions/", views.new_subscriptions, name="new_subscriptions"),
    path("edit-subscription/<int:subscription_id>/", views.edit_subscription, name="edit_subscription"),
    path("cancel-subscription/<int:subscription_id>/", views.cancel_subscription_view, name="cancel_subscription"),
    path("pause-subscription/<int:subscription_id>/", views.pause_subscription_view, name="pause_subscription"),
    path("change-plan/<int:subscription_id>/", views.change_plan_view, name="change_plan"),
    path("apply-coupon/<int:subscription_id>/", views.apply_coupon_view, name="apply_coupon"),
    path("usage/<int:subscription_id>/", views.usage_view, name="usage"),
    path("plans/<int:plan_id>/metered/", views.metered_items_view, name="metered_items"),
    path("coupons/", views.coupons_view, name="coupons"),
    path("coupons/new/", views.new_coupon, name="new_coupon"),
    path("coupons/deactivate/<int:coupon_id>/", views.deactivate_coupon_view, name="deactivate_coupon"),
    path("plans/", views.plans_view, name="plans"),
    path("plans/<int:plan_id>/versions/", views.plan_versions, name="plan_versions"),
    path("subscriptions/<int:subscription_id>/migrate-price/", views.migrate_price,
         name="migrate_price"),
    path("plans/new/", views.new_plan, name="new_plan"),
    path("plans/edit/<int:plan_id>/", views.edit_plan, name="edit_plan"),
    path("delete-subscription/<int:subscription_id>/", views.delete_subscription, name="delete_subscription"),
    path("plans/delete/<int:plan_id>/", views.delete_plan, name="delete_plan"),
]
