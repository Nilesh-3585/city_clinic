from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from accounts.models import User
from .models import (
    ActivityLog,
    Appointment,
    Clinic,
    Doctor,
    DoctorSchedule,
    FamilyMember,
    Feedback,
    Payment,
    Report,
    ScheduleOverride,
    TokenCounter,
    Visit,
)
from .schedule_utils import (
    get_affected_upcoming_appointments,
    validate_override_no_overlap,
    validate_weekly_schedule_no_overlap,
    whatsapp_link,
)


class DoctorScheduleForm(forms.ModelForm):
    class Meta:
        model = DoctorSchedule
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        doctor = cleaned.get("doctor")
        day_of_week = cleaned.get("day_of_week")
        start_time = cleaned.get("start_time")
        end_time = cleaned.get("end_time")
        is_active = cleaned.get("is_active", True) and not cleaned.get("is_holiday", False)

        if doctor is not None and day_of_week is not None and start_time and end_time:
            validate_weekly_schedule_no_overlap(
                doctor=doctor,
                day_of_week=day_of_week,
                start_time=start_time,
                end_time=end_time,
                is_active=is_active,
                exclude_pk=self.instance.pk,
            )
        return cleaned


class ScheduleOverrideForm(forms.ModelForm):
    class Meta:
        model = ScheduleOverride
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        doctor = cleaned.get("doctor")
        override_type = cleaned.get("override_type")
        base_schedule = cleaned.get("base_schedule")
        date = cleaned.get("date")

        if override_type in (ScheduleOverride.TYPE_CANCEL, ScheduleOverride.TYPE_MODIFY) and not base_schedule:
            raise ValidationError("Please select a base schedule to cancel or modify.")

        if doctor and date and override_type:
            temp = ScheduleOverride(
                pk=self.instance.pk,
                clinic=cleaned.get("clinic") or doctor.clinic,
                doctor=doctor,
                date=date,
                base_schedule=base_schedule,
                override_type=override_type,
                name=cleaned.get("name", ""),
                start_time=cleaned.get("start_time"),
                end_time=cleaned.get("end_time"),
                max_tokens=cleaned.get("max_tokens"),
                avg_minutes_per_patient=cleaned.get("avg_minutes_per_patient"),
            )
            validate_override_no_overlap(temp)
        return cleaned


class CopyScheduleForm(forms.Form):
    target_days = forms.MultipleChoiceField(
        choices=DoctorSchedule.DAYS,
        widget=forms.CheckboxSelectMultiple,
        label="Copy selected session(s) to these weekdays",
    )


@admin.register(Clinic)
class ClinicAdmin(admin.ModelAdmin):
    list_display = ("name", "city", "phone", "is_active", "created_at")
    list_filter = ("is_active", "city")
    search_fields = ("name", "city", "phone")


@admin.register(Doctor)
class DoctorAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "clinic",
        "specialization",
        "user",
        "consultation_fee",
        "daily_token_limit",
        "is_active",
        "on_leave",
    )
    list_filter = ("clinic", "is_active", "on_leave")
    search_fields = ("name", "specialization")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "user":
            kwargs["queryset"] = User.objects.filter(role=User.ROLE_DOCTOR)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(DoctorSchedule)
class DoctorScheduleAdmin(admin.ModelAdmin):
    form = DoctorScheduleForm
    list_display = (
        "doctor",
        "day_of_week",
        "name",
        "start_time",
        "end_time",
        "max_tokens",
        "avg_minutes_per_patient",
        "is_active",
        "is_holiday",
    )
    list_filter = ("doctor", "day_of_week", "is_active", "is_holiday")
    search_fields = ("doctor__name", "name")
    actions = ["copy_to_selected_days"]
    readonly_fields = ("affected_patients_preview",)

    def affected_patients_preview(self, obj):
        if not obj.pk:
            return "Save this session first to see upcoming bookings."
        appts = get_affected_upcoming_appointments(obj.doctor, base_schedule=obj)
        if not appts.exists():
            return "No upcoming active bookings affected."
        rows = []
        for a in appts[:20]:
            msg = (
                f"Hello {a.family_member.name}, your appointment (Token #{a.token_number}) "
                f"with {a.doctor.name} on {a.session_date} ({a.session_name}) has a schedule update. "
                f"Please check My Tokens or contact reception."
            )
            wa = whatsapp_link(a.patient_account.phone, msg)
            rows.append(
                f"<li>Token #{a.token_number} — <strong>{a.family_member.name}</strong> "
                f"({a.session_date}) "
                f"<a href='{wa}' target='_blank' rel='noopener'>WhatsApp</a></li>"
            )
        return mark_safe("<ul>" + "".join(rows) + "</ul>")

    affected_patients_preview.short_description = "Upcoming Affected Patients (WhatsApp)"

    @admin.action(description="Copy selected schedule(s) to chosen weekdays")
    def copy_to_selected_days(self, request, queryset):
        if "apply" in request.POST:
            form = CopyScheduleForm(request.POST)
            if form.is_valid():
                days = [int(d) for d in form.cleaned_data["target_days"]]
                created_count = 0
                skipped = []
                for sched in queryset:
                    for day in days:
                        if day == sched.day_of_week:
                            continue
                        try:
                            validate_weekly_schedule_no_overlap(
                                doctor=sched.doctor,
                                day_of_week=day,
                                start_time=sched.start_time,
                                end_time=sched.end_time,
                                is_active=sched.is_active and not sched.is_holiday,
                            )
                            DoctorSchedule.objects.create(
                                doctor=sched.doctor,
                                day_of_week=day,
                                name=sched.name,
                                start_time=sched.start_time,
                                end_time=sched.end_time,
                                max_tokens=sched.max_tokens,
                                avg_minutes_per_patient=sched.avg_minutes_per_patient,
                                is_active=sched.is_active,
                                is_holiday=sched.is_holiday,
                            )
                            created_count += 1
                        except ValidationError as exc:
                            skipped.append(f"{sched.doctor.name} ({dict(DoctorSchedule.DAYS)[day]}): {exc.message}")
                if created_count:
                    self.message_user(request, f"Copied {created_count} schedule(s) successfully.", messages.SUCCESS)
                for err in skipped:
                    self.message_user(request, f"Skipped — {err}", messages.WARNING)
                return redirect(request.get_full_path())
        else:
            form = CopyScheduleForm()

        return render(
            request,
            "admin/copy_schedule.html",
            {
                "title": "Copy selected schedule(s) to weekdays",
                "queryset": queryset,
                "form": form,
                "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
            },
        )


@admin.register(ScheduleOverride)
class ScheduleOverrideAdmin(admin.ModelAdmin):
    form = ScheduleOverrideForm
    list_display = (
        "doctor",
        "date",
        "override_type",
        "base_schedule",
        "name",
        "start_time",
        "end_time",
        "max_tokens",
        "reason",
    )
    list_filter = ("clinic", "doctor", "override_type", "date")
    search_fields = ("doctor__name", "name", "reason")
    readonly_fields = ("affected_patients_preview",)

    def affected_patients_preview(self, obj):
        if not obj.pk or not obj.base_schedule:
            return "No upcoming active bookings affected."
        appts = get_affected_upcoming_appointments(
            obj.doctor, base_schedule=obj.base_schedule, target_date=obj.date
        )
        if not appts.exists():
            return "No upcoming active bookings affected on this date."
        rows = []
        for a in appts:
            msg = (
                f"Hello {a.family_member.name}, your appointment (Token #{a.token_number}) "
                f"with {a.doctor.name} on {a.session_date} ({a.session_name}) has been updated: "
                f"{obj.get_override_type_display()} ({obj.reason or 'Clinic update'}). "
                f"Please check My Tokens or call reception."
            )
            wa = whatsapp_link(a.patient_account.phone, msg)
            rows.append(
                f"<li>Token #{a.token_number} — <strong>{a.family_member.name}</strong> "
                f"<a href='{wa}' target='_blank' rel='noopener'>WhatsApp</a></li>"
            )
        return mark_safe("<ul>" + "".join(rows) + "</ul>")

    affected_patients_preview.short_description = "Affected Patients (WhatsApp)"


@admin.register(FamilyMember)
class FamilyMemberAdmin(admin.ModelAdmin):
    list_display = ("name", "age", "gender", "relation", "owner", "created_at")
    list_filter = ("gender", "relation")
    search_fields = ("name", "owner__username", "owner__phone")


@admin.register(TokenCounter)
class TokenCounterAdmin(admin.ModelAdmin):
    list_display = ("clinic", "doctor", "session_date", "session_key", "last_token")
    list_filter = ("clinic", "doctor", "session_date")


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = (
        "token_number",
        "family_member",
        "doctor",
        "session_date",
        "session_name",
        "status",
        "priority",
        "is_walkin",
    )
    list_filter = ("clinic", "doctor", "session_date", "status", "priority", "is_walkin")
    search_fields = ("family_member__name", "patient_account__phone", "token_number", "session_name")
    ordering = ("-session_date", "-token_number")


@admin.register(Visit)
class VisitAdmin(admin.ModelAdmin):
    list_display = ("appointment", "doctor", "follow_up_date", "created_at")
    list_filter = ("doctor", "follow_up_date")
    search_fields = ("appointment__family_member__name", "diagnosis_summary")


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ("title", "appointment", "file_type", "file_size_bytes", "uploaded_by", "created_at")
    list_filter = ("file_type", "created_at")
    search_fields = ("title", "appointment__family_member__name")


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "receipt_number",
        "appointment",
        "amount",
        "mode",
        "paid_at",
        "refunded_at",
        "refunded_amount",
    )
    list_filter = ("mode", "refund_mode", "paid_at")
    search_fields = ("receipt_number", "appointment__family_member__name")


@admin.register(Feedback)
class FeedbackAdmin(admin.ModelAdmin):
    list_display = ("appointment", "rating", "created_at")
    list_filter = ("rating", "created_at")


@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "target_model", "target_id", "ip_address")
    list_filter = ("action", "target_model", "created_at")
    search_fields = ("action", "target_model", "details", "actor__username")
    ordering = ("-created_at",)