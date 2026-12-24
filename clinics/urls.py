from django.http import HttpResponse
from django.urls import path
from . import views

app_name = "clinics"


def health_check_view(request):
    return HttpResponse("ok", content_type="text/plain", status=200)


urlpatterns = [
    path("health/", health_check_view, name="health"),
    path("book/", views.book_token_view, name="book_token"),
    path("my-tokens/", views.my_tokens_view, name="my_tokens"),
    path("family/add/", views.add_family_view, name="add_family"),
    path("tokens/<str:pk>/cancel/", views.cancel_token_view, name="cancel_token"),
    path("tokens/<str:pk>/reschedule/", views.reschedule_token_view, name="reschedule"),
    path("tokens/<str:pk>/feedback/", views.feedback_view, name="feedback"),
    # Stage 3: Receptionist & Doctor Queue
    path("reception/", views.reception_queue_view, name="reception_queue"),
    path("reception/walkin/", views.walkin_book_view, name="walkin_book"),
    path("queue/<str:pk>/<str:action>/", views.queue_action_view, name="queue_action"),
    path("doctor/", views.doctor_queue_view, name="doctor_queue"),
    path("doctor/visit/<str:pk>/", views.visit_notes_view, name="visit_notes"),
    # Stage 4: Reports, Payments, Refunds & Receipts
    path("reports/upload/<str:pk>/", views.upload_report_view, name="upload_report"),
    path("reports/download/<str:token>/", views.download_report_view, name="download_report"),
    path("payments/record/<str:pk>/", views.record_payment_view, name="record_payment"),
    path("payments/<str:pk>/refund/", views.mark_refunded_view, name="mark_refunded"),
    path("payments/receipt/<str:pk>/", views.receipt_view, name="receipt"),
    path("payments/report/", views.payment_report_view, name="payment_report"),
    # Stage 5: Admin Dashboard, CSV, TV Display & QR Poster
    path("admin-dashboard/", views.admin_dashboard_view, name="admin_dashboard"),
    path("admin-dashboard/export-csv/", views.export_csv_view, name="export_csv"),
    path("tv/", views.tv_display_view, name="tv_display"),
    path("qr-poster/", views.qr_poster_view, name="qr_poster"),
]