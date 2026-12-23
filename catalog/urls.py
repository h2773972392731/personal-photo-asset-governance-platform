from django.urls import path

from . import operation_views, views

urlpatterns = [
    path("healthz/", views.healthz, name="healthz"),
    path("", views.dashboard, name="dashboard"),
    path("scans/folders/", views.scan_folders, name="scan_folders"),
    path("scans/start/", views.start_scan, name="start_scan"),
    path("scans/<int:pk>/status/", views.scan_status, name="scan_status"),
    path(
        "scans/<int:pk>/<slug:action>/", views.change_scan, name="change_scan"
    ),
    path("duplicates/", views.duplicates, name="duplicates"),
    path("duplicates/<slug:digest>/", views.review_exact, name="review_exact"),
    path(
        "exercise/",
        views.duplicates,
        {"exercise": True},
        name="exercise_duplicates",
    ),
    path(
        "exercise/<slug:digest>/",
        views.review_exact,
        {"exercise": True},
        name="exercise_review",
    ),
    path("issues/", views.issues, name="issues"),
    path("processed/", views.inventory, {"processed": True}, name="processed"),
    path("capture-times/", views.capture_times, name="capture_times"),
    path("inventory/", views.inventory, name="inventory"),
    path("previews/<int:pk>/<slug:preset>/", views.preview, name="preview"),
    path(
        "operations/<int:pk>/live/<slug:role>/<int:member_id>/",
        operation_views.live_batch_thumbnail,
        name="live_batch_thumbnail",
    ),
    path("operations/", operation_views.batches, name="operation_batches"),
    path(
        "operations/preview/<int:review_id>/",
        operation_views.isolation_preview,
        name="isolation_preview",
    ),
    path(
        "operations/create/<int:review_id>/",
        operation_views.new_isolation,
        name="new_isolation",
    ),
    path(
        "operations/<int:pk>/",
        operation_views.batch_detail,
        name="operation_detail",
    ),
    path(
        "operations/<int:pk>/status/",
        operation_views.batch_status,
        name="operation_status",
    ),
    path(
        "operations/<int:pk>/change/<slug:action>/",
        operation_views.modify_batch,
        name="operation_change",
    ),
    path(
        "operations/<int:pk>/followup/<slug:kind>/",
        operation_views.followup,
        name="operation_followup",
    ),
]
