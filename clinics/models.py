from django.conf import settings
from django.db import models
from django.utils import timezone


class Clinic(models.Model):
    name = models.CharField(max_length=150, default="City Clinic")
    tagline = models.CharField(max_length=200, blank=True, default="Fast, Friendly Token Booking")
    city = models.CharField(max_length=100, default="Ahmedabad")
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    logo_url = models.URLField(blank=True)
    primary_color = models.CharField(max_length=20, default="#FFC107")  # Yellow
    secondary_color = models.CharField(max_length=20, default="#111111")  # Black
    default_language = models.CharField(max_length=5, default="en")
    consent_text = models.TextField(
        default="I agree to let the clinic store my basic health and booking details to manage my appointment."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.city})"


class Doctor(models.Model):
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="doctors")
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="doctor_profile"
    )
    name = models.CharField(max_length=120)
    specialization = models.CharField(max_length=120, default="General Physician")
    consultation_fee = models.DecimalField(max_digits=8, decimal_places=2, default=300.00)
    daily_token_limit = models.PositiveIntegerField(default=60)
    avg_minutes_per_patient = models.PositiveSmallIntegerField(default=10)
    is_active = models.BooleanField(default=True)
    delay_announcement = models.CharField(max_length=255, blank=True)
    on_leave = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name} - {self.clinic.name}"


class DoctorSchedule(models.Model):
    DAYS = [
        (0, "Monday"),
        (1, "Tuesday"),
        (2, "Wednesday"),
        (3, "Thursday"),
        (4, "Friday"),
        (5, "Saturday"),
        (6, "Sunday"),
    ]
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="schedules")
    day_of_week = models.PositiveSmallIntegerField(choices=DAYS)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_holiday = models.BooleanField(default=False)

    class Meta:
        unique_together = ("doctor", "day_of_week")

    def __str__(self):
        return f"{self.doctor.name} - {self.get_day_of_week_display()} ({self.start_time}-{self.end_time})"


class FamilyMember(models.Model):
    GENDER_CHOICES = [("M", "Male"), ("F", "Female"), ("O", "Other")]
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="family_members"
    )
    name = models.CharField(max_length=120)
    age = models.PositiveSmallIntegerField()
    gender = models.CharField(max_length=1, choices=GENDER_CHOICES)
    relation = models.CharField(max_length=40, default="Self")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.relation})"


class TokenCounter(models.Model):
    """Atomic counter per clinic + doctor + date to guarantee zero duplicate tokens."""
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE)
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE)
    date = models.DateField()
    last_token = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("clinic", "doctor", "date")

    def __str__(self):
        return f"{self.doctor.name} | {self.date} | #{self.last_token}"


class Appointment(models.Model):
    STATUS_BOOKED = "booked"
    STATUS_CHECKED_IN = "checked_in"
    STATUS_CALLED = "called"
    STATUS_SKIPPED = "skipped"
    STATUS_COMPLETED = "completed"
    STATUS_NO_SHOW = "no_show"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_BOOKED, "Booked"),
        (STATUS_CHECKED_IN, "Checked In"),
        (STATUS_CALLED, "Called"),
        (STATUS_SKIPPED, "Skipped"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_NO_SHOW, "No Show"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    PRIORITY_NORMAL = "normal"
    PRIORITY_SENIOR = "senior"
    PRIORITY_EMERGENCY = "emergency"

    PRIORITY_CHOICES = [
        (PRIORITY_NORMAL, "Normal"),
        (PRIORITY_SENIOR, "Senior Citizen"),
        (PRIORITY_EMERGENCY, "Emergency"),
    ]

    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="appointments")
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="appointments")
    patient_account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="appointments"
    )
    family_member = models.ForeignKey(FamilyMember, on_delete=models.PROTECT, related_name="appointments")

    date = models.DateField(default=timezone.localdate)
    token_number = models.PositiveIntegerField()
    reason_for_visit = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_BOOKED)
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL)
    priority_reason = models.CharField(max_length=255, blank=True)
    is_walkin = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["clinic", "doctor", "date", "token_number"],
                name="unique_token_per_clinic_doctor_date",
            )
        ]
        indexes = [
            models.Index(fields=["clinic", "doctor", "date", "status"]),
            models.Index(fields=["patient_account", "-date"]),
        ]

    def __str__(self):
        return f"Token #{self.token_number} - {self.family_member.name} ({self.date})"


class Visit(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="visit")
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE)
    private_notes = models.TextField(blank=True)
    diagnosis_summary = models.TextField(blank=True)
    follow_up_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Visit for Token #{self.appointment.token_number}"


class Report(models.Model):
    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name="reports")
    title = models.CharField(max_length=150)
    storage_key = models.CharField(max_length=500)
    file_type = models.CharField(max_length=50)
    file_size_bytes = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.title} (Token #{self.appointment.token_number})"


class Payment(models.Model):
    MODE_CHOICES = [("cash", "Cash"), ("upi", "UPI")]
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="payment")
    amount = models.DecimalField(max_digits=8, decimal_places=2)
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default="cash")
    receipt_number = models.CharField(max_length=40, unique=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    paid_at = models.DateTimeField(auto_now_add=True)

    # Refund tracking
    refunded_at = models.DateTimeField(null=True, blank=True)
    refunded_amount = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    refund_mode = models.CharField(max_length=10, choices=MODE_CHOICES, null=True, blank=True)
    refund_reference = models.CharField(max_length=64, blank=True, default="")
    refunded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="refunds_processed",
    )

    def __str__(self):
        if self.refunded_at:
            return f"{self.receipt_number} - ₹{self.amount} ({self.mode}) [REFUNDED]"
        return f"{self.receipt_number} - ₹{self.amount} ({self.mode})"


class Feedback(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="feedback")
    rating = models.PositiveSmallIntegerField()  # 1 to 5
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.rating}★ for Token #{self.appointment.token_number}"


class ActivityLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    action = models.CharField(max_length=80)
    target_model = models.CharField(max_length=80)
    target_id = models.CharField(max_length=80)
    details = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["-created_at"])]

    def __str__(self):
        return f"{self.action} on {self.target_model} ({self.created_at})"