from django.urls import path

from . import email_views, views

app_name = "setting"

urlpatterns = [
    path("", views.view_settings, name="view_settings"),

    path("dunning/", views.dunning_settings, name="dunning_settings"),

    path("email-templates/", email_views.email_templates, name="email_templates"),

    path("zatca/<str:step>/", views.zatca_step, name="zatca_step"),

    # Users
    path("users/", views.users_list, name="users_list"),
    path("users/new/", views.new_user, name="new_user"),
    path("users/<int:user_id>/edit/", views.edit_user, name="edit_user"),
    path("users/<int:user_id>/delete/", views.delete_user, name="delete_user"),

    path("users/invite/", views.invite_member, name="invite_member"),
    path("users/invitations/<int:invitation_id>/revoke/", views.revoke_invitation, name="revoke_invitation"),

    # Roles
    path("roles/", views.roles_list, name="roles_list"),
    path("roles/new/", views.new_role, name="new_role"),
    path("roles/<int:role_id>/edit/", views.edit_role, name="edit_role"),
    path("roles/<int:role_id>/delete/", views.delete_role, name="delete_role"),

    # Subscription statuses
    path("statuses/", views.statuses_list, name="statuses_list"),
    path("statuses/new/", views.new_status, name="new_status"),
    path("statuses/<int:status_id>/edit/", views.edit_status, name="edit_status"),
    path("statuses/<int:status_id>/delete/", views.delete_status, name="delete_status"),
]
