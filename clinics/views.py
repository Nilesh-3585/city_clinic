import csv
import os
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import quote
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.db.models import Avg, Case, Count, IntegerField, Sum, Value, When
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from accounts.models import User
from .decorators import doctor_required, receptionist_required, staff_required
from .models import (
    ActivityLog,
    Appointment,
    Clinic,
    Doctor,
    FamilyMember,
    Feedback,
    Payment,
    Report,
    Visit,
)
from .services import create_appointment_atomic

ALLOWED_REPORT_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_REPORT_BYTES = 5 * 1024 * 1024  # 5 MB
REPORT_LINK_MAX_AGE = 300  # 5 minutes

ACTIVE_STATUSES = (
    Appointment.STATUS_BOOKED,
    Appointment.STATUS_CHECKED_IN,
    Appointment.STATUS_CALLED,
    Appointment.STATUS_SKIPPED,
)

admin_required = staff_required([User.ROLE_ADMIN])


def _log_action(request, action: str, target_model: str, target_id, details: str = ""):
    ActivityLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        target_model=target_model,
        target_id=str(target_id),
        details=details,
        ip_address=request.META.get("REMOTE_ADDR"),
    )


def _priority_ordered_qs(qs):
    return qs.annotate(
        priority_rank=Case(
            When(priority=Appointment.PRIORITY_EMERGENCY, then=Value(1)),
            When(priority=Appointment.PRIORITY_SENIOR, then=Value(2)),
            default=Value(3),
            output_field=IntegerField(),
        )
    ).order_by("priority_rank", "token_number")


def _whatsapp_url(phone: str, message: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = f"91{digits}"
    if digits:
        return f"https://wa.me/{digits}?text={quote(message)}"
    return f"https://wa.me/?text={quote(message)}"


def _build_report_links(appt, user_pk):
    links = []
    for rep in appt.reports.all():
        signed = signing.dumps({"report_id": str(rep.pk), "user_id": str(user_pk)})
        url = reverse("clinics:download_report", kwargs={"token": signed})
        links.append({"id": rep.pk, "title": rep.title, "url": url})
    return links


def _find_duplicate_active_token(clinic, doctor, patient_account, member_name: str, appt_date, exclude_pk=None):
    """Return an existing active token for the same person, doctor, and date (case-insensitive name)."""
    target_name = (member_name or "").strip().lower()
    qs = (
        Appointment.objects.filter(
            clinic=clinic,
            doctor=doctor,
            patient_account=patient_account,
            date=appt_date,
            status__in=ACTIVE_STATUSES,
        )
        .select_related("family_member")
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    for appt in qs:
        if (appt.family_member.name or "").strip().lower() == target_name:
            return appt
    return None


def home_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = Doctor.objects.filter(clinic=clinic, is_active=True) if clinic else []
    return render(request, "home.html", {"clinic": clinic, "doctors": doctors})


@login_required
def book_token_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = Doctor.objects.filter(clinic=clinic, is_active=True) if clinic else []
    family_members = FamilyMember.objects.filter(owner=request.user).order_by("created_at")
    today = timezone.localdate()
    max_date = today + timedelta(days=14)

    if request.method == "POST":
        doctor_id = request.POST.get("doctor_id")
        family_id = request.POST.get("family_member_id")
        new_name = request.POST.get("new_member_name", "").strip()
        new_age = request.POST.get("new_member_age", "").strip()
        new_gender = request.POST.get("new_member_gender", "M")
        date_str = request.POST.get("date", today.isoformat())
        reason = request.POST.get("reason", "").strip()

        doctor = get_object_or_404(Doctor, pk=doctor_id, clinic=clinic, is_active=True)

        if doctor.on_leave:
            messages.error(request, f"{doctor.name} is currently on leave.")
            return redirect("clinics:book_token")

        try:
            appt_date = date.fromisoformat(date_str)
        except ValueError:
            messages.error(request, "Invalid date selected.")
            return redirect("clinics:book_token")

        if appt_date < today or appt_date > max_date:
            messages.error(request, "Please choose today or a date within the next 14 days.")
            return redirect("clinics:book_token")

        if family_id == "new" or not family_id:
            if not new_name or not new_age.isdigit():
                messages.error(request, "Please enter patient name and valid age.")
                return redirect("clinics:book_token")

            # Check duplicate before creating a new FamilyMember record
            existing_dup = _find_duplicate_active_token(
                clinic=clinic,
                doctor=doctor,
                patient_account=request.user,
                member_name=new_name,
                appt_date=appt_date,
            )
            if existing_dup:
                messages.error(
                    request,
                    f"An active token (#{existing_dup.token_number}) already exists for "
                    f"{existing_dup.family_member.name} with {doctor.name} on "
                    f"{appt_date.strftime('%b %d, %Y')}. You can view or reschedule it in My Tokens.",
                )
                return redirect("clinics:my_tokens")

            member = FamilyMember.objects.create(
                owner=request.user,
                name=new_name.title(),
                age=int(new_age),
                gender=new_gender,
                relation="Self" if not family_members.exists() else "Family",
            )
        else:
            member = get_object_or_404(FamilyMember, pk=family_id, owner=request.user)
            existing_dup = _find_duplicate_active_token(
                clinic=clinic,
                doctor=doctor,
                patient_account=request.user,
                member_name=member.name,
                appt_date=appt_date,
            )
            if existing_dup:
                messages.error(
                    request,
                    f"An active token (#{existing_dup.token_number}) already exists for "
                    f"{member.name} with {doctor.name} on "
                    f"{appt_date.strftime('%b %d, %Y')}. You can view or reschedule it in My Tokens.",
                )
                return redirect("clinics:my_tokens")

        try:
            appt = create_appointment_atomic(
                clinic=clinic,
                doctor=doctor,
                patient_account=request.user,
                family_member=member,
                appt_date=appt_date,
                reason_for_visit=reason,
            )
            messages.success(
                request,
                f"Booked! Token #{appt.token_number} for {member.name} with {doctor.name} on {appt_date.strftime('%b %d, %Y')}.",
            )
            return redirect("clinics:my_tokens")
        except (ValueError, RuntimeError) as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "clinics/book_token.html",
        {
            "clinic": clinic,
            "doctors": doctors,
            "family_members": family_members,
            "today": today.isoformat(),
            "max_date": max_date.isoformat(),
        },
    )


@login_required
def my_tokens_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    now_local = timezone.localtime()
    show_all = request.GET.get("show_all") == "1"

    appointments = (
        Appointment.objects.filter(patient_account=request.user)
        .select_related("doctor", "family_member", "payment")
        .prefetch_related("reports")
        .order_by("-date", "-token_number")
    )

    PRIORITY_ORDER = {
        Appointment.PRIORITY_EMERGENCY: 0,
        Appointment.PRIORITY_SENIOR: 1,
        Appointment.PRIORITY_NORMAL: 2,
    }

    has_active_today = False
    active_items = []
    history_items = []

    for appt in appointments:
        is_today = appt.date == today
        is_future = appt.date > today
        is_active = (is_today or is_future) and appt.status in ACTIVE_STATUSES
        current_token = None
        people_ahead = None
        est_wait = None
        est_visit_time = None
        in_cabin_ahead = False

        if is_today and appt.status in ACTIVE_STATUSES:
            has_active_today = True

            current_called = (
                Appointment.objects.filter(
                    clinic=appt.clinic,
                    doctor=appt.doctor,
                    date=today,
                    status=Appointment.STATUS_CALLED,
                )
                .order_by("token_number")
                .first()
            )
            current_token = current_called.token_number if current_called else None

            if appt.status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN):
                waiting_qs = list(
                    Appointment.objects.filter(
                        clinic=appt.clinic,
                        doctor=appt.doctor,
                        date=today,
                        status__in=[Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN],
                    ).only("pk", "priority", "token_number")
                )
                waiting_qs.sort(
                    key=lambda a: (
                        PRIORITY_ORDER.get(a.priority, 9),
                        a.token_number,
                    )
                )
                waiting_ahead = 0
                for a in waiting_qs:
                    if a.pk == appt.pk:
                        break
                    waiting_ahead += 1

                people_ahead = waiting_ahead
                in_cabin_ahead = current_called is not None
                wait_count = waiting_ahead + (1 if in_cabin_ahead else 0)
                est_wait = wait_count * appt.doctor.avg_minutes_per_patient
                est_visit_time = now_local + timedelta(minutes=est_wait)

        item = {
            "appt": appt,
            "is_today": is_today,
            "is_future": is_future,
            "current_token": current_token,
            "people_ahead": people_ahead,
            "in_cabin_ahead": in_cabin_ahead,
            "est_wait": est_wait,
            "est_visit_time": est_visit_time,
            "report_links": _build_report_links(appt, request.user.pk),
            "has_feedback": hasattr(appt, "feedback"),
            "payment": getattr(appt, "payment", None),
        }

        if is_active:
            active_items.append(item)
        else:
            history_items.append(item)

    total_history_count = len(history_items)
    has_more_history = (not show_all) and total_history_count > 5
    visible_history_items = history_items if show_all else history_items[:5]

    return render(
        request,
        "clinics/my_tokens.html",
        {
            "clinic": clinic,
            "active_items": active_items,
            "history_items": visible_history_items,
            "total_history_count": total_history_count,
            "has_more_history": has_more_history,
            "show_all": show_all,
            "today": today,
            "has_active_today": has_active_today,
            "last_updated": now_local,
        },
    )


@login_required
def add_family_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        age = request.POST.get("age", "").strip()
        gender = request.POST.get("gender", "M")
        relation = request.POST.get("relation", "Family").strip()
        if not name or not age.isdigit():
            messages.error(request, "Please enter a valid name and age.")
        else:
            FamilyMember.objects.create(
                owner=request.user,
                name=name.title(),
                age=int(age),
                gender=gender,
                relation=relation,
            )
            messages.success(request, f"Added {name.title()} to your family list.")
            return redirect("clinics:book_token")
    return render(request, "clinics/add_family.html", {"clinic": clinic})


@login_required
def cancel_token_view(request, pk):
    appt = get_object_or_404(Appointment, pk=pk, patient_account=request.user)
    if request.method == "POST" and appt.status in (
        Appointment.STATUS_BOOKED,
        Appointment.STATUS_CHECKED_IN,
    ):
        appt.status = Appointment.STATUS_CANCELLED
        appt.save(update_fields=["status"])
        messages.info(request, f"Token #{appt.token_number} has been cancelled.")
    return redirect("clinics:my_tokens")


@login_required
def reschedule_token_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    old_appt = get_object_or_404(Appointment, pk=pk, patient_account=request.user)
    today = timezone.localdate()
    max_date = today + timedelta(days=14)

    if request.method == "POST":
        new_date_str = request.POST.get("date", "")
        try:
            new_date = date.fromisoformat(new_date_str)
        except ValueError:
            messages.error(request, "Invalid date.")
            return redirect("clinics:reschedule", pk=pk)

        if new_date < today or new_date > max_date:
            messages.error(request, "Please select today or a date within 14 days.")
            return redirect("clinics:reschedule", pk=pk)

        existing_dup = _find_duplicate_active_token(
            clinic=old_appt.clinic,
            doctor=old_appt.doctor,
            patient_account=request.user,
            member_name=old_appt.family_member.name,
            appt_date=new_date,
            exclude_pk=old_appt.pk,
        )
        if existing_dup:
            messages.error(
                request,
                f"An active token (#{existing_dup.token_number}) already exists for "
                f"{old_appt.family_member.name} with {old_appt.doctor.name} on "
                f"{new_date.strftime('%b %d, %Y')}.",
            )
            return redirect("clinics:my_tokens")

        try:
            new_appt = create_appointment_atomic(
                clinic=old_appt.clinic,
                doctor=old_appt.doctor,
                patient_account=request.user,
                family_member=old_appt.family_member,
                appt_date=new_date,
                reason_for_visit=old_appt.reason_for_visit,
            )
            old_appt.status = Appointment.STATUS_CANCELLED
            old_appt.save(update_fields=["status"])
            messages.success(
                request,
                f"Rescheduled! New Token #{new_appt.token_number} on {new_date.strftime('%b %d, %Y')}.",
            )
            return redirect("clinics:my_tokens")
        except (ValueError, RuntimeError) as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "clinics/reschedule.html",
        {
            "clinic": clinic,
            "appt": old_appt,
            "today": today.isoformat(),
            "max_date": max_date.isoformat(),
        },
    )


# ---------------- STAGE 3: RECEPTIONIST & DOCTOR QUEUE ---------------- #

@receptionist_required
def reception_queue_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    doctors = Doctor.objects.filter(clinic=clinic, is_active=True) if clinic else []
    selected_doctor_id = request.GET.get("doctor")
    doctor = (
        doctors.filter(pk=selected_doctor_id).first()
        if selected_doctor_id
        else doctors.first()
    )

    queue_items = []
    active_items = []
    done_items = []
    current_called = None
    next_waiting = None

    STATUS_ORDER = {
        Appointment.STATUS_CALLED: 0,
        Appointment.STATUS_CHECKED_IN: 1,
        Appointment.STATUS_BOOKED: 1,
        Appointment.STATUS_SKIPPED: 2,
    }
    PRIORITY_ORDER = {
        Appointment.PRIORITY_EMERGENCY: 0,
        Appointment.PRIORITY_SENIOR: 1,
        Appointment.PRIORITY_NORMAL: 2,
    }
    DONE_ORDER = {
        Appointment.STATUS_COMPLETED: 0,
        Appointment.STATUS_NO_SHOW: 1,
        Appointment.STATUS_CANCELLED: 2,
    }

    login_url = request.build_absolute_uri(reverse("accounts:patient_login"))
    if doctor:
        all_today = (
            Appointment.objects.filter(clinic=clinic, doctor=doctor, date=today)
            .select_related("family_member", "patient_account", "payment", "visit")
            .prefetch_related("reports")
        )
        current_called = all_today.filter(status=Appointment.STATUS_CALLED).order_by("token_number").first()
        for appt in _priority_ordered_qs(all_today):
            phone = appt.patient_account.phone or ""
            wa_msg = (
                f"Hello {appt.family_member.name}, your Token #{appt.token_number} at "
                f"{clinic.name} with {doctor.name} is {appt.get_status_display()}. "
                f"Track live queue here: {login_url}"
            )
            wa_link = _whatsapp_url(phone, wa_msg) if phone else ""

            report_links = _build_report_links(appt, request.user.pk)
            report_wa = ""
            if report_links:
                report_titles = ", ".join(r["title"] for r in report_links)
                rep_msg = (
                    f"Hello {appt.family_member.name}, your report ({report_titles}) from "
                    f"{clinic.name} (Token #{appt.token_number}) is ready. "
                    f"Log in to view/download: {login_url}"
                )
                report_wa = _whatsapp_url(phone, rep_msg)

            followup_wa = ""
            visit = getattr(appt, "visit", None)
            if phone and visit and visit.follow_up_date:
                fu_msg = (
                    f"Reminder from {clinic.name}: {appt.family_member.name}'s follow-up "
                    f"with {doctor.name} is on {visit.follow_up_date.strftime('%b %d, %Y')}. "
                    f"Book token: {login_url}"
                )
                followup_wa = _whatsapp_url(phone, fu_msg)

            payment = getattr(appt, "payment", None)
            item = {
                "appt": appt,
                "payment": payment,
                "wa_link": wa_link,
                "report_wa": report_wa,
                "followup_wa": followup_wa,
                "report_links": report_links,
            }
            queue_items.append(item)

            if appt.status in (
                Appointment.STATUS_COMPLETED,
                Appointment.STATUS_CANCELLED,
                Appointment.STATUS_NO_SHOW,
            ):
                done_items.append(item)
            else:
                active_items.append(item)

        active_items.sort(
            key=lambda x: (
                STATUS_ORDER.get(x["appt"].status, 9),
                PRIORITY_ORDER.get(x["appt"].priority, 9),
                x["appt"].token_number,
            )
        )
        done_items.sort(
            key=lambda x: (
                DONE_ORDER.get(x["appt"].status, 9),
                x["appt"].token_number,
            )
        )

        next_waiting = next(
            (
                x["appt"]
                for x in active_items
                if x["appt"].status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN)
            ),
            None,
        )

    today_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
    today_end = today_start + timedelta(days=1)

    today_payments = (
        Payment.objects.filter(appointment__clinic=clinic, appointment__date=today)
        if clinic
        else Payment.objects.none()
    )
    gross_collected = today_payments.aggregate(total=Sum("amount"))["total"] or 0

    today_refunds = (
        Payment.objects.filter(
            appointment__clinic=clinic,
            refunded_at__gte=today_start,
            refunded_at__lt=today_end,
        )
        if clinic
        else Payment.objects.none()
    )
    refunded_today_total = today_refunds.aggregate(total=Sum("refunded_amount"))["total"] or 0
    net_collected = gross_collected - refunded_today_total

    waiting_count = sum(
        1 for x in active_items if x["appt"].status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN)
    )
    completed_count = sum(
        1 for x in done_items if x["appt"].status == Appointment.STATUS_COMPLETED
    )
    cancelled_count = sum(
        1 for x in done_items if x["appt"].status in (Appointment.STATUS_CANCELLED, Appointment.STATUS_NO_SHOW)
    )

    return render(
        request,
        "clinics/reception_queue.html",
        {
            "clinic": clinic,
            "doctors": doctors,
            "doctor": doctor,
            "today": today,
            "current_called": current_called,
            "next_waiting": next_waiting,
            "queue_items": queue_items,
            "active_items": active_items,
            "done_items": done_items,
            "summary": {
                "waiting": waiting_count,
                "completed": completed_count,
                "cancelled": cancelled_count,
                "collected": net_collected,
                "refunded_today": refunded_today_total,
            },
        },
    )


@receptionist_required
def queue_action_view(request, pk, action):
    appt = get_object_or_404(Appointment, pk=pk)
    if request.method == "POST":
        if action == "check_in":
            appt.status = Appointment.STATUS_CHECKED_IN
        elif action == "call":
            Appointment.objects.filter(
                clinic=appt.clinic,
                doctor=appt.doctor,
                date=appt.date,
                status=Appointment.STATUS_CALLED,
            ).update(status=Appointment.STATUS_COMPLETED)
            appt.status = Appointment.STATUS_CALLED
        elif action == "skip":
            appt.status = Appointment.STATUS_SKIPPED
        elif action == "recall":
            appt.status = Appointment.STATUS_CHECKED_IN
        elif action == "complete":
            appt.status = Appointment.STATUS_COMPLETED
        elif action == "no_show":
            appt.status = Appointment.STATUS_NO_SHOW
        else:
            messages.error(request, "Unknown action.")
            return redirect("clinics:reception_queue")

        appt.save(update_fields=["status", "updated_at"])
        _log_action(
            request,
            f"queue_{action}",
            "Appointment",
            appt.pk,
            f"Token #{appt.token_number} -> {appt.status}",
        )
        messages.success(request, f"Token #{appt.token_number} marked as {appt.get_status_display()}.")

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("clinics:reception_queue")


@receptionist_required
def walkin_book_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = Doctor.objects.filter(clinic=clinic, is_active=True) if clinic else []
    today = timezone.localdate()

    if request.method == "POST":
        doctor_id = request.POST.get("doctor_id")
        name = request.POST.get("name", "").strip()
        age = request.POST.get("age", "").strip()
        gender = request.POST.get("gender", "M")
        phone = request.POST.get("phone", "").strip()
        reason = request.POST.get("reason", "").strip()
        priority = request.POST.get("priority", Appointment.PRIORITY_NORMAL)
        priority_reason = request.POST.get("priority_reason", "").strip()

        doctor = get_object_or_404(Doctor, pk=doctor_id, clinic=clinic, is_active=True)
        if not name or not age.isdigit():
            messages.error(request, "Please enter a valid patient name and age.")
            return redirect("clinics:walkin_book")

        if priority in (Appointment.PRIORITY_SENIOR, Appointment.PRIORITY_EMERGENCY) and not priority_reason:
            messages.error(request, "Please record a reason for Senior Citizen or Emergency priority.")
            return redirect("clinics:walkin_book")

        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) >= 10:
            norm_phone = f"+91{digits[-10:]}"
            patient_user, _ = User.objects.get_or_create(
                phone=norm_phone,
                defaults={
                    "username": f"p_{norm_phone.replace('+', '')}",
                    "role": User.ROLE_PATIENT,
                    "consent_accepted": True,
                    "consent_accepted_at": timezone.now(),
                },
            )
        else:
            patient_user, _ = User.objects.get_or_create(
                username="walkin_desk",
                defaults={"role": User.ROLE_PATIENT},
            )

        member = FamilyMember.objects.create(
            owner=patient_user,
            name=name.title(),
            age=int(age),
            gender=gender,
            relation="Walk-in",
        )

        try:
            appt = create_appointment_atomic(
                clinic=clinic,
                doctor=doctor,
                patient_account=patient_user,
                family_member=member,
                appt_date=today,
                reason_for_visit=reason,
                priority=priority,
                priority_reason=priority_reason,
                is_walkin=True,
            )
            appt.status = Appointment.STATUS_CHECKED_IN
            appt.save(update_fields=["status"])
            _log_action(
                request,
                "walkin_created",
                "Appointment",
                appt.pk,
                f"Walk-in Token #{appt.token_number} ({priority}) for {member.name}",
            )
            messages.success(request, f"Walk-in added! Token #{appt.token_number} for {member.name}.")
            return redirect("clinics:reception_queue")
        except (ValueError, RuntimeError) as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "clinics/walkin_book.html",
        {"clinic": clinic, "doctors": doctors, "today": today},
    )


@doctor_required
def doctor_queue_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    doctor = Doctor.objects.filter(clinic=clinic, user=request.user).first()
    if not doctor:
        doctor = Doctor.objects.filter(clinic=clinic, is_active=True).first()

    if request.method == "POST" and doctor:
        doctor.delay_announcement = request.POST.get("delay_announcement", "").strip()
        doctor.on_leave = request.POST.get("on_leave") == "on"
        doctor.save(update_fields=["delay_announcement", "on_leave"])
        _log_action(
            request,
            "doctor_announcement",
            "Doctor",
            doctor.pk,
            f"on_leave={doctor.on_leave} | msg={doctor.delay_announcement}",
        )
        messages.success(request, "Doctor status updated for waiting patients.")
        return redirect("clinics:doctor_queue")

    queue = []
    if doctor:
        qs = (
            Appointment.objects.filter(clinic=clinic, doctor=doctor, date=today)
            .exclude(status=Appointment.STATUS_CANCELLED)
            .select_related("family_member")
            .prefetch_related("reports")
        )
        queue = _priority_ordered_qs(qs)

    return render(
        request,
        "clinics/doctor_queue.html",
        {"clinic": clinic, "doctor": doctor, "today": today, "queue": queue},
    )


@doctor_required
def visit_notes_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    appt = get_object_or_404(
        Appointment.objects.prefetch_related("reports"),
        pk=pk,
    )
    visit, _ = Visit.objects.get_or_create(
        appointment=appt,
        defaults={"doctor": appt.doctor},
    )
    history = (
        Visit.objects.filter(appointment__family_member=appt.family_member)
        .exclude(pk=visit.pk)
        .select_related("appointment")
        .order_by("-created_at")[:5]
    )

    if request.method == "POST":
        visit.diagnosis_summary = request.POST.get("diagnosis_summary", "").strip()
        visit.private_notes = request.POST.get("private_notes", "").strip()
        follow_str = request.POST.get("follow_up_date", "").strip()
        visit.follow_up_date = date.fromisoformat(follow_str) if follow_str else None
        visit.save()
        if appt.status != Appointment.STATUS_COMPLETED:
            appt.status = Appointment.STATUS_COMPLETED
            appt.save(update_fields=["status"])
        _log_action(request, "visit_notes_saved", "Visit", visit.pk, f"Token #{appt.token_number}")
        messages.success(request, f"Saved notes for Token #{appt.token_number}.")
        return redirect("clinics:doctor_queue")

    return render(
        request,
        "clinics/visit_notes.html",
        {
            "clinic": clinic,
            "appt": appt,
            "visit": visit,
            "history": history,
            "report_links": _build_report_links(appt, request.user.pk),
        },
    )


# ---------------- STAGE 4: REPORTS, PAYMENTS, REFUNDS, RECEIPTS & FEEDBACK ---------------- #

@receptionist_required
def upload_report_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    appt = get_object_or_404(Appointment.objects.prefetch_related("reports"), pk=pk)
    title_value = ""

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        title_value = title
        uploaded = request.FILES.get("file")

        if not title or not uploaded:
            messages.error(request, "Please provide a report title and choose a file.")
            return render(
                request,
                "clinics/upload_report.html",
                {
                    "clinic": clinic,
                    "appt": appt,
                    "report_links": _build_report_links(appt, request.user.pk),
                    "title_value": title_value,
                },
            )

        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in ALLOWED_REPORT_EXTS:
            messages.error(request, "Only PDF, JPG, JPEG, and PNG files are allowed.")
            return render(
                request,
                "clinics/upload_report.html",
                {
                    "clinic": clinic,
                    "appt": appt,
                    "report_links": _build_report_links(appt, request.user.pk),
                    "title_value": title_value,
                },
            )

        if uploaded.size > MAX_REPORT_BYTES:
            messages.error(request, "File is too large. Maximum allowed size is 5 MB.")
            return render(
                request,
                "clinics/upload_report.html",
                {
                    "clinic": clinic,
                    "appt": appt,
                    "report_links": _build_report_links(appt, request.user.pk),
                    "title_value": title_value,
                },
            )

        reports_dir = settings.MEDIA_ROOT / "reports"
        os.makedirs(reports_dir, exist_ok=True)
        fs = FileSystemStorage(location=reports_dir)
        safe_name = f"{uuid.uuid4().hex}{ext}"
        fs.save(safe_name, uploaded)

        report = Report.objects.create(
            appointment=appt,
            title=title,
            storage_key=f"reports/{safe_name}",
            file_type=uploaded.content_type or ext.lstrip("."),
            file_size_bytes=uploaded.size,
            uploaded_by=request.user,
        )
        _log_action(request, "report_uploaded", "Report", report.pk, f"Token #{appt.token_number} | {title}")
        messages.success(request, f"Uploaded report '{title}' for Token #{appt.token_number}.")
        return redirect("clinics:reception_queue")

    return render(
        request,
        "clinics/upload_report.html",
        {
            "clinic": clinic,
            "appt": appt,
            "report_links": _build_report_links(appt, request.user.pk),
            "title_value": title_value,
        },
    )


@login_required
def download_report_view(request, token):
    try:
        data = signing.loads(token, max_age=REPORT_LINK_MAX_AGE)
    except signing.SignatureExpired:
        return HttpResponseForbidden("This download link has expired. Please refresh the page.")
    except signing.BadSignature:
        return HttpResponseForbidden("Invalid download link.")

    report = get_object_or_404(Report, pk=data.get("report_id"))
    appt = report.appointment
    is_staff = request.user.is_superuser or request.user.role in (
        User.ROLE_RECEPTIONIST,
        User.ROLE_DOCTOR,
        User.ROLE_ADMIN,
    )
    if not is_staff and appt.patient_account_id != request.user.pk:
        return HttpResponseForbidden("You do not have permission to view this report.")

    file_path = settings.MEDIA_ROOT / report.storage_key
    if not file_path.exists():
        raise Http404("Report file not found.")

    _log_action(request, "report_downloaded", "Report", report.pk, f"Token #{appt.token_number}")
    return FileResponse(open(file_path, "rb"), as_attachment=True, filename=os.path.basename(report.storage_key))


@receptionist_required
def record_payment_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    appt = get_object_or_404(Appointment, pk=pk)

    if clinic and appt.clinic_id != clinic.pk:
        return HttpResponseForbidden("This appointment does not belong to your clinic.")

    if appt.status in (Appointment.STATUS_CANCELLED, Appointment.STATUS_NO_SHOW):
        messages.error(request, "Cannot record a new payment for a cancelled or no-show appointment.")
        return redirect("clinics:reception_queue")

    existing = getattr(appt, "payment", None)
    if existing:
        return redirect("clinics:receipt", pk=existing.pk)

    if request.method == "POST":
        amount = request.POST.get("amount", "").strip()
        mode = request.POST.get("mode", "cash")
        try:
            amt_val = float(amount)
            if amt_val <= 0:
                raise ValueError
        except ValueError:
            messages.error(request, "Please enter a valid payment amount.")
            return redirect("clinics:record_payment", pk=pk)

        receipt_no = f"REC-{timezone.localdate().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        payment = Payment.objects.create(
            appointment=appt,
            amount=amt_val,
            mode=mode if mode in ("cash", "upi") else "cash",
            receipt_number=receipt_no,
            recorded_by=request.user,
        )
        _log_action(request, "payment_recorded", "Payment", payment.pk, f"{receipt_no} | ₹{amt_val} | {mode}")
        messages.success(request, f"Payment recorded! Receipt: {receipt_no}")
        return redirect("clinics:receipt", pk=payment.pk)

    return render(request, "clinics/record_payment.html", {"clinic": clinic, "appt": appt})


@receptionist_required
def mark_refunded_view(request, pk):
    if request.method != "POST":
        return HttpResponseForbidden("POST required.")

    clinic = Clinic.objects.filter(is_active=True).first()
    payment = get_object_or_404(Payment.objects.select_related("appointment"), pk=pk)
    appt = payment.appointment

    if clinic and appt.clinic_id != clinic.pk:
        return HttpResponseForbidden("This payment does not belong to your clinic.")

    if appt.status not in (Appointment.STATUS_CANCELLED, Appointment.STATUS_NO_SHOW):
        messages.error(request, "Refunds are only allowed for cancelled or no-show appointments.")
        return redirect("clinics:reception_queue")

    refund_mode = request.POST.get("refund_mode", "cash")
    if refund_mode not in ("cash", "upi"):
        refund_mode = "cash"
    refund_ref = request.POST.get("refund_reference", "").strip() if refund_mode == "upi" else ""

    updated = Payment.objects.filter(pk=payment.pk, refunded_at__isnull=True).update(
        refunded_at=timezone.now(),
        refunded_amount=payment.amount,
        refund_mode=refund_mode,
        refund_reference=refund_ref,
        refunded_by=request.user,
    )

    if updated == 1:
        ref_note = f" | ref={refund_ref}" if refund_ref else ""
        _log_action(
            request,
            "payment_refunded",
            "Payment",
            payment.pk,
            f"{payment.receipt_number} | ₹{payment.amount} | {refund_mode}{ref_note}",
        )
        messages.success(
            request,
            f"Refund recorded for Token #{appt.token_number} (₹{payment.amount} via {refund_mode.upper()}).",
        )
    else:
        messages.info(request, f"Payment {payment.receipt_number} was already refunded.")

    return redirect("clinics:reception_queue")


@login_required
def receipt_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    payment = get_object_or_404(Payment, pk=pk)
    appt = payment.appointment
    is_staff = request.user.is_superuser or request.user.role in (
        User.ROLE_RECEPTIONIST,
        User.ROLE_DOCTOR,
        User.ROLE_ADMIN,
    )
    if not is_staff and appt.patient_account_id != request.user.pk:
        return HttpResponseForbidden("You do not have permission to view this receipt.")

    return render(request, "clinics/receipt.html", {"clinic": clinic, "payment": payment, "appt": appt})


@login_required
def feedback_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    appt = get_object_or_404(Appointment, pk=pk, patient_account=request.user)
    if hasattr(appt, "feedback"):
        messages.info(request, "You have already submitted feedback for this visit.")
        return redirect("clinics:my_tokens")

    if request.method == "POST":
        rating = request.POST.get("rating", "5")
        comment = request.POST.get("comment", "").strip()
        if not rating.isdigit() or not (1 <= int(rating) <= 5):
            messages.error(request, "Please select a rating between 1 and 5.")
        else:
            Feedback.objects.create(appointment=appt, rating=int(rating), comment=comment)
            messages.success(request, "Thank you for your feedback!")
            return redirect("clinics:my_tokens")

    return render(request, "clinics/feedback.html", {"clinic": clinic, "appt": appt})


# ---------------- STAGE 5: ADMIN ANALYTICS, CSV, TV DISPLAY & QR POSTER ---------------- #

@admin_required
def admin_dashboard_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    today_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
    today_end = today_start + timedelta(days=1)

    today_appts = Appointment.objects.filter(clinic=clinic, date=today) if clinic else Appointment.objects.none()
    stats = {
        "total_today": today_appts.count(),
        "completed_today": today_appts.filter(status=Appointment.STATUS_COMPLETED).count(),
        "waiting_today": today_appts.filter(status__in=[Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN]).count(),
        "cancelled_today": today_appts.filter(status=Appointment.STATUS_CANCELLED).count(),
        "no_show_today": today_appts.filter(status=Appointment.STATUS_NO_SHOW).count(),
        "walkin_today": today_appts.filter(is_walkin=True).count(),
    }

    today_payments = Payment.objects.filter(appointment__clinic=clinic, appointment__date=today) if clinic else Payment.objects.none()
    gross_total = today_payments.aggregate(total=Sum("amount"))["total"] or 0
    revenue_cash = today_payments.filter(mode="cash").aggregate(total=Sum("amount"))["total"] or 0
    revenue_upi = today_payments.filter(mode="upi").aggregate(total=Sum("amount"))["total"] or 0

    today_refunds = (
        Payment.objects.filter(
            appointment__clinic=clinic,
            refunded_at__gte=today_start,
            refunded_at__lt=today_end,
        )
        if clinic
        else Payment.objects.none()
    )
    refunded_total = today_refunds.aggregate(total=Sum("refunded_amount"))["total"] or 0
    refunded_cash = today_refunds.filter(refund_mode="cash").aggregate(total=Sum("refunded_amount"))["total"] or 0
    refunded_upi = today_refunds.filter(refund_mode="upi").aggregate(total=Sum("refunded_amount"))["total"] or 0

    revenue_total = gross_total - refunded_total
    revenue_cash -= refunded_cash
    revenue_upi -= refunded_upi

    avg_rating = Feedback.objects.filter(appointment__clinic=clinic).aggregate(avg=Avg("rating"))["avg"]

    seven_days = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        cnt = Appointment.objects.filter(clinic=clinic, date=d).count() if clinic else 0
        seven_days.append({"date": d.strftime("%b %d"), "count": cnt})

    recent_logs = ActivityLog.objects.select_related("actor").order_by("-created_at")[:15]

    return render(
        request,
        "clinics/admin_dashboard.html",
        {
            "clinic": clinic,
            "today": today,
            "stats": stats,
            "revenue_total": revenue_total,
            "revenue_cash": revenue_cash,
            "revenue_upi": revenue_upi,
            "refunded_total": refunded_total,
            "avg_rating": round(avg_rating, 1) if avg_rating else "N/A",
            "seven_days": seven_days,
            "recent_logs": recent_logs,
        },
    )


@admin_required
def export_csv_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="city_clinic_report_{timezone.localdate()}.csv"'

    writer = csv.writer(response)
    writer.writerow(["Date", "Token", "Patient", "Age", "Gender", "Doctor", "Status", "Priority", "Walk-In", "Amount (INR)", "Mode", "Receipt No", "Refunded Amount", "Refund Mode", "Refund Ref", "Refunded At"])

    appts = (
        Appointment.objects.filter(clinic=clinic)
        .select_related("family_member", "doctor", "payment")
        .order_by("-date", "token_number")
    )
    for appt in appts:
        pay = getattr(appt, "payment", None)
        writer.writerow([
            appt.date,
            appt.token_number,
            appt.family_member.name,
            appt.family_member.age,
            appt.family_member.gender,
            appt.doctor.name,
            appt.get_status_display(),
            appt.get_priority_display(),
            "Yes" if appt.is_walkin else "No",
            pay.amount if pay else "",
            pay.get_mode_display() if pay else "",
            pay.receipt_number if pay else "",
            pay.refunded_amount if (pay and pay.refunded_at) else "",
            pay.get_refund_mode_display() if (pay and pay.refunded_at) else "",
            pay.refund_reference if (pay and pay.refunded_at) else "",
            pay.refunded_at.isoformat() if (pay and pay.refunded_at) else "",
        ])

    return response


def tv_display_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    doctor = Doctor.objects.filter(clinic=clinic, is_active=True).first() if clinic else None

    current_called = None
    upcoming = []
    if doctor:
        all_today = Appointment.objects.filter(clinic=clinic, doctor=doctor, date=today).select_related("family_member")
        current_called = all_today.filter(status=Appointment.STATUS_CALLED).order_by("token_number").first()
        upcoming_qs = all_today.filter(status__in=[Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN])
        upcoming = list(_priority_ordered_qs(upcoming_qs)[:6])

    return render(
        request,
        "clinics/tv_display.html",
        {
            "clinic": clinic,
            "doctor": doctor,
            "today": today,
            "current_called": current_called,
            "upcoming": upcoming,
        },
    )


def qr_poster_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    booking_url = request.build_absolute_uri(reverse("accounts:patient_login"))
    qr_image_url = f"https://api.qrserver.com/v1/create-qr-code/?size=320x320&data={quote(booking_url)}"
    return render(
        request,
        "clinics/qr_poster.html",
        {
            "clinic": clinic,
            "booking_url": booking_url,
            "qr_image_url": qr_image_url,
        },
    )