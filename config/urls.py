from django.contrib import admin
from django.urls import include, path
from clinics.views import home_view

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("clinic/", include("clinics.urls")),
    path("", home_view, name="home"),
]