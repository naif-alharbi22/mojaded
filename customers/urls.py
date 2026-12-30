from django.urls import path
from . import views
from .views import customers_view , new_customer , edit_customer

app_name = "customers"

urlpatterns = [
    path("", customers_view, name="customers"),
    path("new-customer/", new_customer, name="new_customer"),
    path("edit-customer/<int:customer_id>/", edit_customer, name="edit_customer"),
    path("import/", views.import_customers, name="import"),
    path("import/errors.csv", views.import_error_report, name="import_errors"),
    path("import/template.csv", views.import_template, name="import_template"),
    path("export-customer/<int:customer_id>/", views.export_customer_data, name="export_customer"),
    path("anonymise-customer/<int:customer_id>/", views.anonymise_customer_data, name="anonymise_customer"),
    path("delete-customer/<int:customer_id>/", views.delete_customer, name="delete_customer"),
]
