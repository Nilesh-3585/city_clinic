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
    name = models.CharField(max_length=80, blank=True, default="Session")
    start_time = models.TimeField()
    end_time = models.TimeField()
    max_tokens = models.PositiveIntegerField(default=30)
    avg_minutes_per_patient = models.PositiveSmallIntegerField(default=10)
    is_active = models.BooleanField(default=True)
    is_holiday = models.BooleanField(default=False)

    class Meta:
        ordering = ["doctor", "day_of_week", "start_time"]
        indexes = [
            models.Index(fields=["doctor", "day_of_week", "is_active"]),
        ]

    @property
    def is_overnight(self):
        return self.end_time < self.start_time

    def session_key(self):
        return f"sched_{self.pk}"

    def __str__(self):
        label = self.name or "Session"
        overnight = " (+1 day)" if self.is_overnight else ""
        status = "" if (self.is_active and not self.is_holiday) else " [Inactive]"
        return (
            f"{self.doctor.name} - {self.get_day_of_week_display()} - "
            f"{label} ({self.start_time.strftime('%H:%M')}-{self.end_time.strftime('%H:%M')}{overnight}){status}"
        )


class ScheduleOverride(models.Model):
    TYPE_CANCEL = "cancel"
    TYPE_MODIFY = "modify"
    TYPE_EXTRA = "extra"
    OVERRIDE_TYPES = [
        (TYPE_CANCEL, "Cancel Session"),
        (TYPE_MODIFY, "Modify Timing / Limits"),
        (TYPE_EXTRA, "Add Extra Session"),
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
        help_text="Required for Cancel/Modify. Leave blank for Add Extra Session.",
    )
    override_type = models.CharField(max_length=10, choices=OVERRIDE_TYPES)
    name = models.CharField(max_length=80, blank=True, default="")
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    max_tokens = models.PositiveIntegerField(null=True, blank=True)
    avg_minutes_per_patient = models.PositiveSmallIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "doctor", "start_time"]
        indexes = [
            models.Index(fields=["doctor", "date"]),
        ]

    @property
    def is_overnight(self):
        return bool(self.start_time and self.end_time and self.end_time < self.start_time)

    def session_key(self):
        if self.override_type == self.TYPE_EXTRA:
            return f"ovr_{self.pk}"
        if self.base_schedule_id:
            return f"sched_{self.base_schedule_id}"
        return f"ovr_{self.pk}"

    def __str__(self):
        return f"{self.doctor.name} | {self.date} | {self.get_override_type_display()} ({self.name or self.base_schedule_id})"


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
    """Atomic counter per clinic + doctor + session_date + session_key to prevent duplicate tokens."""
    clinic = models.ForeignKey(Clinic, on_delete=models.CASCADE)
    doctor = models.ForeignKey(Doctor, on_delete=models.CASCADE)
    session_date = models.DateField()
    session_key = models.CharField(max_length=64, default="legacy")
    last_token = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("clinic", "doctor", "session_date", "session_key")

    def __str__(self):
        return f"{self.doctor.name} | {self.session_date} | {self.session_key} | #{self.last_token}"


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

    # Legacy date field kept in sync with session_date for backwards compatibility
    date = models.DateField(default=timezone.localdate)
    session_date = models.DateField(default=timezone.localdate)
    session = models.ForeignKey(
        DoctorSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="appointments",
    )
    session_override = models.ForeignKey(
        ScheduleOverride,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="appointments",
    )
    session_key = models.CharField(max_length=64, default="legacy")

    # Snapshot of session details at booking time (never rewritten by future schedule edits)
    session_name = models.CharField(max_length=80, blank=True, default="")
    session_start_time = models.TimeField(null=True, blank=True)
    session_end_time = models.TimeField(null=True, blank=True)
    session_avg_minutes = models.PositiveSmallIntegerField(null=True, blank=True)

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
                fields=["clinic", "doctor", "session_date", "session_key", "token_number"],
                name="unique_token_per_clinic_doctor_session_date",
            )
        ]
        indexes = [
            models.Index(fields=["clinic", "doctor", "session_date", "session_key", "status"]),
            models.Index(fields=["clinic", "doctor", "date", "status"]),
            models.Index(fields=["patient_account", "-session_date"]),
        ]

    def __str__(self):
        return f"Token #{self.token_number} - {self.family_member.name} ({self.session_date} {self.session_name})"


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