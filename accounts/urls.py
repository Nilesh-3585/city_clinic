from django.urls import path
from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.patient_login_view, name="patient_login"),
    path("verify-otp/", views.verify_otp_view, name="verify_otp"),
    path("staff-login/", views.staff_login_view, name="staff_login"),
    path("logout/", views.logout_view, name="logout"),
]