from django.urls import include, path

from operations import views as operations_views

urlpatterns = [path("", include("accounts.urls")), path("", include("registers.urls"))]
urlpatterns += [
    path("admin/backups/", operations_views.backups, name="backups"),
    path("admin/backups/<str:filename>/", operations_views.download, name="backup-download"),
]

handler400 = "core.errors_views.bad_request"
handler403 = "core.errors_views.permission_denied"
handler404 = "core.errors_views.page_not_found"
handler500 = "core.errors_views.server_error"
