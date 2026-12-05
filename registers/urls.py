from django.urls import path

from . import views, workviews

urlpatterns = [
    path(
        "registers/<uuid:register_id>/work/<str:tab>/",
        workviews.workspace,
        name="register-workspace",
    ),
    path(
        "registers/<uuid:register_id>/timetable/upload-ocr/",
        workviews.parse_timetable_upload,
        name="timetable-upload-ocr",
    ),
    path(
        "registers/<uuid:register_id>/timetable/apply-slots/",
        workviews.apply_timetable_slots,
        name="timetable-apply-slots",
    ),
    path(
        "registers/<uuid:register_id>/attendance/toggle/",
        workviews.toggle_attendance_cell,
        name="attendance-toggle-cell",
    ),
    path(
        "registers/<uuid:register_id>/attendance/save-matrix/",
        workviews.save_attendance_matrix,
        name="attendance-save-matrix",
    ),
    path(
        "registers/<uuid:register_id>/preview/save/",
        workviews.save_preview_edits,
        name="preview-save-edits",
    ),
    path(
        "registers/<uuid:register_id>/holidays/upload-ocr/",
        workviews.parse_holiday_upload,
        name="holiday-upload-ocr",
    ),
    path(
        "registers/<uuid:register_id>/holidays/apply/",
        workviews.apply_holidays_batch,
        name="holiday-apply-batch",
    ),
    path("exports/<uuid:export_id>/download/", workviews.download_export, name="export-download"),
    path("exports/<uuid:export_id>/preview/", workviews.export_preview, name="export-preview"),
    path("", views.register_list, name="register-list"),
    path("analytics/academic-risk/", workviews.academic_risk_dashboard, name="academic-risk"),
    path("registers/new/", views.setup, name="register-create"),
    path("registers/<uuid:register_id>/", views.setup, name="register-setup"),
    path("registers/<uuid:register_id>/archive/", views.archive, name="register-archive"),
    path("api/registers/<uuid:register_id>/", views.update_api, name="register-update-api"),
]
