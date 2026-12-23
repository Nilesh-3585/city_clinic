from django.conf import settings
from django.db import models
from django.utils import timezone


class Clinic(models.Model):
    name = models.CharField(max_length=150)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=100, default="Ahmedabad")
    phone = models.CharField(max_length=20, blank=True)
    tagline = models.CharField(max_length=255, blank=True)
    logo_url = models.URLField(blank=True)
    primary_color = models.CharField(max_length=20, default="#0d6efd")
    secondary_color = models.CharField(max_length=20, default="#6c757d")
    default_language = models.CharField(max_length=10, default="en")
    consent_text = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.city})"


class Doctor(models.Model):
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="doctors")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="doctor_profiles",
    )
    name = models.CharField(max_length=150)
    specialization = models.CharField(max_length=150, blank=True)
    consultation_fee = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    daily_token_limit = models.PositiveIntegerField(default=30)
    avg_minutes_per_patient = models.PositiveIntegerField(default=10)
    is_active = models.BooleanField(default=True)
    on_leave = models.BooleanField(default=False)
    delay_announcement = models.CharField(max_length=255, blank=True)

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
    day_of_week = models.IntegerField(choices=DAYS)
    name = models.CharField(max_length=100)
    start_time = models.TimeField()
    end_time = models.TimeField()
    max_tokens = models.PositiveIntegerField()
    avg_minutes_per_patient = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["day_of_week", "start_time"]
        indexes = [
            models.Index(fields=["doctor", "day_of_week", "is_active"]),
        ]

    def session_key(self) -> str:
        return f"sched_{self.pk}"

    def __str__(self):
        return (
            f"{self.doctor.name} | {self.get_day_of_week_display()} | "
            f"{self.name} ({self.start_time.strftime('%H:%M')}-{self.end_time.strftime('%H:%M')})"
        )


class ScheduleOverride(models.Model):
    TYPE_CANCEL = "cancel"
    TYPE_MODIFY = "modify"
    TYPE_EXTRA = "extra"
    TYPE_CHOICES = [
        (TYPE_CANCEL, "Cancel session"),
        (TYPE_MODIFY, "Modify session"),
        (TYPE_EXTRA, "Extra session"),
    ]

    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE, related_name="schedule_overrides")
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="schedule_overrides")
    date = models.DateField()
    base_schedule = models.ForeignKey(
        DoctorSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="overrides",
    )
    override_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    name = models.CharField(max_length=100, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    max_tokens = models.PositiveIntegerField(null=True, blank=True)
    avg_minutes_per_patient = models.PositiveIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "start_time"]
        indexes = [
            models.Index(fields=["doctor", "date"]),
        ]

    def session_key(self) -> str:
        if self.override_type == self.TYPE_EXTRA:
            return f"ovr_{self.pk}"
        if self.base_schedule_id:
            return f"sched_{self.base_schedule_id}"
        return f"ovr_{self.pk}"

    def __str__(self):
        return f"{self.doctor.name} | {self.date} | {self.get_override_type_display()}"


class FamilyMember(models.Model):
    GENDER_CHOICES = [("M", "Male"), ("F", "Female"), ("O", "Other")]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="family_members"
    )
    name = models.CharField(max_length=150)
    age = models.PositiveIntegerField()
    gender = models.CharField(max_length=1, choices=GENDER_CHOICES, default="M")
    relation = models.CharField(max_length=50, default="Self")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Patient profile"
        verbose_name_plural = "Patient profiles"

    def __str__(self):
        return f"{self.name} ({self.age}y, {self.relation})"


class TokenCounter(models.Model):
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE)
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE)
    session_date = models.DateField(default=timezone.localdate)
    session_key = models.CharField(max_length=64, default="default")
    last_token = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("clinic", "doctor", "session_date", "session_key")

    def __str__(self):
        return f"{self.doctor.name} | {self.session_date} | {self.session_key} -> #{self.last_token}"


class Appointment(models.Model):
    STATUS_BOOKED = "booked"
    STATUS_CHECKED_IN = "checked_in"
    STATUS_CALLED = "called"
    STATUS_COMPLETED = "completed"
    STATUS_SKIPPED = "skipped"
    STATUS_NO_SHOW = "no_show"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_BOOKED, "Booked"),
        (STATUS_CHECKED_IN, "Checked In"),
        (STATUS_CALLED, "Called"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_SKIPPED, "Skipped"),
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
    family_member = models.ForeignKey(FamilyMember, on_delete=models.CASCADE, related_name="appointments")

    # Legacy date retained for backwards compatibility
    date = models.DateField(default=timezone.localdate)

    # Session snapshot fields
    session_date = models.DateField(default=timezone.localdate)
    session = models.ForeignKey(
        DoctorSchedule, on_delete=models.SET_NULL, null=True, blank=True, related_name="appointments"
    )
    session_override = models.ForeignKey(
        ScheduleOverride, on_delete=models.SET_NULL, null=True, blank=True, related_name="appointments"
    )
    session_key = models.CharField(max_length=64, default="default")
    session_name = models.CharField(max_length=100, blank=True)
    session_start_time = models.TimeField(null=True, blank=True)
    session_end_time = models.TimeField(null=True, blank=True)
    session_avg_minutes = models.PositiveIntegerField(null=True, blank=True)

    token_number = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_BOOKED)
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL)
    priority_reason = models.CharField(max_length=255, blank=True)
    reason_for_visit = models.CharField(max_length=255, blank=True)
    is_walkin = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["clinic", "doctor", "session_date", "session_key", "status"]),
            models.Index(fields=["patient_account", "-session_date"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["clinic", "doctor", "session_date", "session_key", "token_number"],
                name="unique_token_per_clinic_doctor_session_date",
            )
        ]

    def __str__(self):
        return (
            f"Token #{self.token_number} | {self.family_member.name} | "
            f"{self.doctor.name} ({self.session_date} {self.session_name})"
        )


class Visit(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="visit")
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE, related_name="visits")
    diagnosis_summary = models.TextField(blank=True)
    private_notes = models.TextField(blank=True)
    follow_up_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Visit for Token #{self.appointment.token_number} - {self.appointment.family_member.name}"


class Report(models.Model):
    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name="reports")
    title = models.CharField(max_length=150)
    storage_key = models.CharField(max_length=255)
    file_type = models.CharField(max_length=100, blank=True)
    file_size_bytes = models.PositiveIntegerField(default=0)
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
    receipt_number = models.CharField(max_length=64, unique=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recorded_payments"
    )
    paid_at = models.DateTimeField(auto_now_add=True)

    refunded_at = models.DateTimeField(null=True, blank=True)
    refunded_amount = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    refund_mode = models.CharField(max_length=10, choices=MODE_CHOICES, null=True, blank=True)
    refund_reference = models.CharField(max_length=100, null=True, blank=True)
    refunded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="refunded_payments"
    )

    def __str__(self):
        return f"{self.receipt_number} - ₹{self.amount} ({self.mode})"


class Feedback(models.Model):
    appointment = models.OneToOneField(Appointment, on_delete=models.CASCADE, related_name="feedback")
    rating = models.PositiveSmallIntegerField()
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Token #{self.appointment.token_number} - {self.rating}/5"


class ActivityLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    action = models.CharField(max_length=100)
    target_model = models.CharField(max_length=100)
    target_id = models.CharField(max_length=100, blank=True)
    details = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} | {self.action} | {self.target_model}({self.target_id})"