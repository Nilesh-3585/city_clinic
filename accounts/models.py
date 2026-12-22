from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class User(AbstractUser):
    ROLE_PATIENT = "patient"
    ROLE_RECEPTIONIST = "receptionist"
    ROLE_DOCTOR = "doctor"
    ROLE_ADMIN = "admin"

    ROLE_CHOICES = [
        (ROLE_PATIENT, "Patient"),
        (ROLE_RECEPTIONIST, "Receptionist"),
        (ROLE_DOCTOR, "Doctor"),
        (ROLE_ADMIN, "Admin"),
    ]

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_PATIENT)
    phone = models.CharField(max_length=15, blank=True, null=True, unique=True)
    preferred_language = models.CharField(
        max_length=5,
        choices=[("en", "English"), ("hi", "Hindi"), ("gu", "Gujarati")],
        default="en",
    )
    consent_accepted = models.BooleanField(default=False)
    consent_accepted_at = models.DateTimeField(blank=True, null=True)

    def __str__(self):
        label = self.phone if self.role == self.ROLE_PATIENT and self.phone else self.username
        return f"{label} ({self.role})"


class OTPCode(models.Model):
    phone = models.CharField(max_length=15, db_index=True)
    code_hash = models.CharField(max_length=128)
    attempts = models.PositiveSmallIntegerField(default=0)
    is_used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        indexes = [
            models.Index(fields=["phone", "-created_at"]),
        ]

    def is_expired(self):
        return timezone.now() > self.expires_at

    def __str__(self):
        return f"OTP for {self.phone} (used={self.is_used})"