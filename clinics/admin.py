from datetime import time
from urllib.parse import quote
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django_mongodb_backend import transaction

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
    validate_weekly_schedule_no_overlap,
    validate_weekly_schedule_rows,
)

ACTIVE_BOOKING_STATUSES = [
    Appointment.STATUS_BOOKED,
    Appointment.STATUS_CHECKED_IN,
    Appointment.STATUS_CALLED,
    Appointment.STATUS_SKIPPED,
]


def _whatsapp_link(phone: str, text: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = f"91{digits}"
    if digits:
        return f"https://wa.me/{digits}?text={quote(text)}"
    return f"https://wa.me/?text={quote(text)}"


def _parse_hhmm(val: str):
    parts = val.strip().split(":")
    if len(parts) < 2:
        raise ValueError("Invalid time")
    h, m = int(parts[0]), int(parts[1])
    return time(h, m)


def _upcoming_bookings_for_schedule(sched: DoctorSchedule):
    today = timezone.localdate()
    return list(
        Appointment.objects.filter(
            doctor=sched.doctor,
            session=sched,
            session_date__gte=today,
            status__in=ACTIVE_BOOKING_STATUSES,
        )
        .select_related("family_member", "patient_account", "clinic")
        .order_by("session_date", "token_number")
    )


def _build_affected_entries(sched: DoctorSchedule, action_label: str):
    entries = []
    for appt in _upcoming_bookings_for_schedule(sched):
        phone = appt.patient_account.phone or ""
        msg = (
            f"Hello {appt.family_member.name}, your Token #{appt.token_number} at "
            f"{appt.clinic.name} with {sched.doctor.name} ({appt.session_name}) on "
            f"{appt.session_date.strftime('%b %d, %Y')} is affected because the session "
            f"was {action_label}. Please contact the clinic desk for updates."
        )
        entries.append(
            {
                "patient": appt.family_member.name,
                "phone": phone,
                "token_number": appt.token_number,
                "session_date": appt.session_date.strftime("%b %d, %Y"),
                "session_name": appt.session_name or sched.name,
                "action_label": action_label,
                "wa_url": _whatsapp_link(phone, msg),
            }
        )
    return entries


@admin.register(Clinic)
class ClinicAdmin(admin.ModelAdmin):
    list_display = ("name", "city", "phone", "is_active")
    list_filter = ("city", "is_active")


@admin.register(Doctor)
class DoctorAdmin(admin.ModelAdmin):
    list_display = ("name", "clinic", "specialization", "consultation_fee", "is_active", "on_leave", "weekly_schedule_link")
    list_filter = ("clinic", "is_active", "on_leave")
    search_fields = ("name", "specialization")
    readonly_fields = ("weekly_schedule_link",)

    def weekly_schedule_link(self, obj):
        if not obj.pk:
            return "Save doctor first."
        url = reverse("admin:clinics_doctorschedule_set_weekly_doc", args=[obj.pk])
        return format_html('<a class="button" href="{}">Set weekly schedule</a>', url)

    weekly_schedule_link.short_description = "Weekly Schedule"


@admin.register(DoctorSchedule)
class DoctorScheduleAdmin(admin.ModelAdmin):
    list_display = (
        "doctor",
        "day_of_week",
        "name",
        "start_time",
        "end_time",
        "max_tokens",
        "avg_minutes_per_patient",
        "is_active",
    )
    list_filter = ("doctor", "day_of_week", "is_active")
    ordering = ("doctor", "day_of_week", "start_time")
    change_list_template = "admin/clinics/doctorschedule_changelist.html"
    readonly_fields = ("affected_patients_preview",)
    actions = ["copy_to_weekdays"]

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "set-weekly/",
                self.admin_site.admin_view(self.set_weekly_schedule_view),
                name="clinics_doctorschedule_set_weekly",
            ),
            path(
                "set-weekly/<str:doctor_id>/",
                self.admin_site.admin_view(self.set_weekly_schedule_view),
                name="clinics_doctorschedule_set_weekly_doc",
            ),
            path(
                "copy-schedule/",
                self.admin_site.admin_view(self.copy_schedule_view),
                name="clinics_doctorschedule_copy_schedule",
            ),
        ]
        return custom_urls + urls

    def has_weekly_permission(self, request) -> bool:
        """
        Single-clinic permission gate: requires is_staff plus both
        add_doctorschedule and change_doctorschedule.
        NOTE: Add clinic-level scoping before onboarding a second clinic.
        """
        return bool(
            request.user.is_authenticated
            and request.user.is_staff
            and request.user.has_perm("clinics.add_doctorschedule")
            and request.user.has_perm("clinics.change_doctorschedule")
        )

    def affected_patients_preview(self, obj):
        if not obj or not obj.pk:
            return "Save this session first to see upcoming bookings."
        entries = _build_affected_entries(obj, "updated")
        if not entries:
            return "No upcoming booked patients for this session."
        items = "".join(
            f'<li>#{e["token_number"]} {e["patient"]} ({e["session_date"]}) '
            f'<a href="{e["wa_url"]}" target="_blank" rel="noopener">WhatsApp</a></li>'
            for e in entries
        )
        return format_html("<ul>{}</ul>", format_html(items))

    affected_patients_preview.short_description = "Upcoming Affected Patients (WhatsApp)"

    def save_model(self, request, obj, form, change):
        validate_weekly_schedule_no_overlap(
            obj.doctor,
            obj.day_of_week,
            obj.start_time,
            obj.end_time,
            exclude_pk=obj.pk if change else None,
        )
        super().save_model(request, obj, form, change)

    def set_weekly_schedule_view(self, request, doctor_id=None):
        if not self.has_weekly_permission(request):
            raise PermissionDenied("You do not have permission to manage weekly schedules.")

        doctors = list(Doctor.objects.select_related("clinic").filter(is_active=True).order_by("name"))
        selected_doctor = None
        req_doc_id = doctor_id or request.POST.get("doctor_id") or request.GET.get("doctor_id")
        if req_doc_id:
            selected_doctor = get_object_or_404(Doctor.objects.select_related("clinic"), pk=req_doc_id)
        elif doctors:
            selected_doctor = doctors[0]

        days_meta = list(DoctorSchedule.DAYS)
        days_data = []
        form_errors = []
        affected_patients = []
        needs_confirmation = False

        def _load_saved_days(doc):
            grouped = {d: [] for d, _ in days_meta}
            if doc:
                for s in DoctorSchedule.objects.filter(doctor=doc).order_by("day_of_week", "start_time"):
                    grouped[s.day_of_week].append(
                        {
                            "id": str(s.pk),
                            "name": s.name,
                            "start_time": s.start_time.strftime("%H:%M"),
                            "end_time": s.end_time.strftime("%H:%M"),
                            "max_tokens": str(s.max_tokens),
                            "avg_minutes_per_patient": str(s.avg_minutes_per_patient),
                            "is_active": s.is_active,
                            "error": "",
                        }
                    )
            result = []
            for d, label in days_meta:
                rows = grouped[d]
                if not rows:
                    rows = [
                        {
                            "id": "",
                            "name": "",
                            "start_time": "",
                            "end_time": "",
                            "max_tokens": "",
                            "avg_minutes_per_patient": "",
                            "is_active": True,
                            "error": "",
                        }
                    ]
                result.append({"day_of_week": d, "label": label, "rows": rows})
            return result

        if request.method == "POST" and selected_doctor:
            confirm_affected = request.POST.get("confirm_affected") == "1"
            existing_map = {
                str(s.pk): s for s in DoctorSchedule.objects.filter(doctor=selected_doctor)
            }
            submitted_ids = set()
            parsed_valid_rows = []
            days_data = []
            row_lookup = {}

            for d, label in days_meta:
                ids = request.POST.getlist(f"day_{d}_id")
                names = request.POST.getlist(f"day_{d}_name")
                starts = request.POST.getlist(f"day_{d}_start_time")
                ends = request.POST.getlist(f"day_{d}_end_time")
                max_toks = request.POST.getlist(f"day_{d}_max_tokens")
                avg_mins = request.POST.getlist(f"day_{d}_avg_minutes")
                actives = request.POST.getlist(f"day_{d}_is_active")

                count = max(len(names), len(starts), len(ends), len(max_toks), len(avg_mins), len(ids), 0)
                day_rows = []

                for i in range(count):
                    rid = ids[i].strip() if i < len(ids) else ""
                    name = names[i].strip() if i < len(names) else ""
                    st_raw = starts[i].strip() if i < len(starts) else ""
                    et_raw = ends[i].strip() if i < len(ends) else ""
                    mt_raw = max_toks[i].strip() if i < len(max_toks) else ""
                    am_raw = avg_mins[i].strip() if i < len(avg_mins) else ""
                    is_active = str(i) in actives

                    row_dict = {
                        "id": rid,
                        "name": name,
                        "start_time": st_raw,
                        "end_time": et_raw,
                        "max_tokens": mt_raw,
                        "avg_minutes_per_patient": am_raw,
                        "is_active": is_active,
                        "error": "",
                    }
                    day_rows.append(row_dict)
                    row_lookup[(d, i)] = row_dict

                    # Completely blank row = no session
                    if not any([name, st_raw, et_raw, mt_raw, am_raw]):
                        continue

                    # Partially filled row = error
                    if not all([name, st_raw, et_raw, mt_raw, am_raw]):
                        err = "Complete all fields for this session or leave the whole row blank."
                        row_dict["error"] = err
                        form_errors.append(f"{label} (row {i + 1}): {err}")
                        continue

                    try:
                        st_obj = _parse_hhmm(st_raw)
                        et_obj = _parse_hhmm(et_raw)
                    except ValueError:
                        err = "Use valid HH:MM times."
                        row_dict["error"] = err
                        form_errors.append(f"{label} (row {i + 1}): {err}")
                        continue

                    if not mt_raw.isdigit() or not am_raw.isdigit():
                        err = "Max tokens and minutes per patient must be whole positive numbers."
                        row_dict["error"] = err
                        form_errors.append(f"{label} (row {i + 1}): {err}")
                        continue

                    mt_val = int(mt_raw)
                    am_val = int(am_raw)
                    if rid:
                        submitted_ids.add(rid)

                    parsed_valid_rows.append(
                        {
                            "day_of_week": d,
                            "row_index": i,
                            "id": rid or None,
                            "name": name,
                            "start_time": st_obj,
                            "end_time": et_obj,
                            "max_tokens": mt_val,
                            "avg_minutes_per_patient": am_val,
                            "is_active": is_active,
                        }
                    )

                if not day_rows:
                    day_rows.append(
                        {
                            "id": "",
                            "name": "",
                            "start_time": "",
                            "end_time": "",
                            "max_tokens": "",
                            "avg_minutes_per_patient": "",
                            "is_active": True,
                            "error": "",
                        }
                    )
                days_data.append({"day_of_week": d, "label": label, "rows": day_rows})

            # Cross-row / full-week overlap & positive number validation
            if not form_errors:
                week_errors = validate_weekly_schedule_rows(parsed_valid_rows)
                for err_obj in week_errors:
                    key = (err_obj["day_of_week"], err_obj["row_index"])
                    if key in row_lookup:
                        row_lookup[key]["error"] = err_obj["message"]
                    day_label = dict(days_meta)[err_obj["day_of_week"]]
                    form_errors.append(f"{day_label}: {err_obj['message']}")

            # Check upcoming bookings on changed or removed sessions
            sessions_to_deactivate = []
            sessions_to_delete = []

            if not form_errors:
                # 1. Existing rows removed from the form
                for existing_id, existing_obj in existing_map.items():
                    if existing_id not in submitted_ids:
                        entries = _build_affected_entries(existing_obj, "removed/deactivated")
                        if entries:
                            affected_patients.extend(entries)
                            sessions_to_deactivate.append(existing_obj)
                        else:
                            sessions_to_delete.append(existing_obj)

                # 2. Existing rows modified
                for row in parsed_valid_rows:
                    rid = row["id"]
                    if rid and rid in existing_map:
                        ex = existing_map[rid]
                        changed = (
                            ex.day_of_week != row["day_of_week"]
                            or ex.name != row["name"]
                            or ex.start_time != row["start_time"]
                            or ex.end_time != row["end_time"]
                            or ex.max_tokens != row["max_tokens"]
                            or ex.avg_minutes_per_patient != row["avg_minutes_per_patient"]
                            or ex.is_active != row["is_active"]
                        )
                        if changed:
                            entries = _build_affected_entries(ex, "modified")
                            if entries:
                                affected_patients.extend(entries)

                if affected_patients and not confirm_affected:
                    needs_confirmation = True
                else:
                    # Save entire week atomically using django_mongodb_backend.transaction
                    with transaction.atomic():
                        for row in parsed_valid_rows:
                            rid = row["id"]
                            if rid and rid in existing_map:
                                ex = existing_map[rid]
                                ex.day_of_week = row["day_of_week"]
                                ex.name = row["name"]
                                ex.start_time = row["start_time"]
                                ex.end_time = row["end_time"]
                                ex.max_tokens = row["max_tokens"]
                                ex.avg_minutes_per_patient = row["avg_minutes_per_patient"]
                                ex.is_active = row["is_active"]
                                ex.save()
                            else:
                                DoctorSchedule.objects.create(
                                    doctor=selected_doctor,
                                    day_of_week=row["day_of_week"],
                                    name=row["name"],
                                    start_time=row["start_time"],
                                    end_time=row["end_time"],
                                    max_tokens=row["max_tokens"],
                                    avg_minutes_per_patient=row["avg_minutes_per_patient"],
                                    is_active=row["is_active"],
                                )

                        # Never delete sessions that have upcoming bookings; deactivate them instead
                        for ex in sessions_to_deactivate:
                            if ex.is_active:
                                ex.is_active = False
                                ex.save(update_fields=["is_active"])

                        for ex in sessions_to_delete:
                            ex.delete()

                    messages.success(
                        request,
                        f"Weekly schedule saved for {selected_doctor.name}.",
                    )
                    return redirect(
                        reverse("admin:clinics_doctorschedule_set_weekly_doc", args=[selected_doctor.pk])
                    )
        else:
            days_data = _load_saved_days(selected_doctor)

        context = {
            **self.admin_site.each_context(request),
            "title": "Set weekly schedule",
            "doctors": doctors,
            "selected_doctor": selected_doctor,
            "days_data": days_data,
            "days_meta": days_meta,
            "form_errors": form_errors,
            "affected_patients": affected_patients,
            "needs_confirmation": needs_confirmation,
            "opts": self.model._meta,
        }
        return render(request, "admin/clinics/set_weekly_schedule.html", context)

    def copy_to_weekdays(self, request, queryset):
        selected = ",".join(str(obj.pk) for obj in queryset)
        return redirect(f"{reverse('admin:clinics_doctorschedule_copy_schedule')}?ids={selected}")

    copy_to_weekdays.short_description = "Copy selected schedule(s) to chosen weekdays"

    def copy_schedule_view(self, request):
        ids_str = request.GET.get("ids") or request.POST.get("ids", "")
        ids = [i for i in ids_str.split(",") if i]
        schedules = list(DoctorSchedule.objects.filter(pk__in=ids))

        if request.method == "POST":
            target_days = [int(d) for d in request.POST.getlist("days")]
            created = 0
            skipped = 0
            for s in schedules:
                for d in target_days:
                    if d == s.day_of_week:
                        continue
                    try:
                        validate_weekly_schedule_no_overlap(
                            s.doctor, d, s.start_time, s.end_time
                        )
                        DoctorSchedule.objects.create(
                            doctor=s.doctor,
                            day_of_week=d,
                            name=s.name,
                            start_time=s.start_time,
                            end_time=s.end_time,
                            max_tokens=s.max_tokens,
                            avg_minutes_per_patient=s.avg_minutes_per_patient,
                            is_active=s.is_active,
                        )
                        created += 1
                    except Exception:
                        skipped += 1
            messages.success(request, f"Copied {created} schedule(s). Skipped {skipped} overlapping/duplicate.")
            return redirect("admin:clinics_doctorschedule_changelist")

        context = {
            **self.admin_site.each_context(request),
            "title": "Copy schedules to weekdays",
            "schedules": schedules,
            "ids": ids_str,
            "days": DoctorSchedule.DAYS,
        }
        return render(request, "admin/copy_schedule.html", context)


@admin.register(ScheduleOverride)
class ScheduleOverrideAdmin(admin.ModelAdmin):
    list_display = ("doctor", "date", "override_type", "name", "start_time", "end_time", "reason")
    list_filter = ("clinic", "doctor", "override_type", "date")
    search_fields = ("name", "reason")


@admin.register(FamilyMember)
class FamilyMemberAdmin(admin.ModelAdmin):
    list_display = ("name", "owner", "age", "gender", "relation")
    search_fields = ("name", "owner__phone")


@admin.register(TokenCounter)
class TokenCounterAdmin(admin.ModelAdmin):
    list_display = ("clinic", "doctor", "session_date", "session_key", "last_token")
    list_filter = ("clinic", "doctor", "session_date")


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("token_number", "family_member", "doctor", "session_date", "session_name", "status", "priority")
    list_filter = ("clinic", "doctor", "session_date", "status", "priority")
    search_fields = ("family_member__name", "patient_account__phone")


admin.site.register(Visit)
admin.site.register(Report)
admin.site.register(Payment)
admin.site.register(Feedback)
admin.site.register(ActivityLog)