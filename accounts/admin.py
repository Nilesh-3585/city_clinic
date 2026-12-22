from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import User, OTPCode


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (
        ("Clinic Role & Patient Info", {"fields": ("role", "phone", "preferred_language", "consent_accepted", "consent_accepted_at")}),
    )
    list_display = ("username", "phone", "role", "is_staff", "is_active")
    list_filter = ("role", "is_staff")


@admin.register(OTPCode)
class OTPCodeAdmin(admin.ModelAdmin):
    list_display = ("phone", "attempts", "is_used", "created_at", "expires_at")
    list_filter = ("is_used",)