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
from django.db.models import Avg, Sum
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
from .services import (
    ACTIVE_STATUSES,
    create_appointment_atomic,
    get_bookable_sessions_for_date,
    resolve_sessions_for_date,
)

ALLOWED_REPORT_EXTS = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_REPORT_BYTES = 5 * 1024 * 1024  # 5 MB
REPORT_LINK_MAX_AGE = 300  # 5 minutes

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


def _queue_sort_key(appt):
    """One shared queue order: priority -> checked-in -> token number."""
    priority_rank = {
        Appointment.PRIORITY_EMERGENCY: 0,
        Appointment.PRIORITY_SENIOR: 1,
        Appointment.PRIORITY_NORMAL: 2,
    }.get(appt.priority, 9)
    checked_in_rank = 0 if appt.status == Appointment.STATUS_CHECKED_IN else 1
    return (priority_rank, checked_in_rank, appt.token_number)


def _get_active_session_tabs(clinic, doctor, ref_date=None):
    """
    Build session tabs from saved schedules/overrides.
    Includes yesterday's overnight sessions if still running or holding waiting patients.
    Auto-selects the running session, otherwise the next upcoming one.
    """
    today = ref_date or timezone.localdate()
    yesterday = today - timedelta(days=1)

    tabs = []
    for s in resolve_sessions_for_date(clinic, doctor, yesterday, include_cancelled=False):
        if s["is_overnight"] and (s["is_running"] or s["waiting_count"] > 0):
            s["label_date"] = yesterday
            tabs.append(s)

    for s in resolve_sessions_for_date(clinic, doctor, today, include_cancelled=False):
        if (not s["is_ended"]) or s["waiting_count"] > 0:
            s["label_date"] = today
            tabs.append(s)

    default_tab = next((t for t in tabs if t["is_running"]), None)
    if not default_tab:
        default_tab = next((t for t in tabs if not t["is_ended"]), None)
    if not default_tab and tabs:
        default_tab = tabs[0]

    return tabs, default_tab


def _estimate_wait_and_time(appt, waiting_ahead: int, in_cabin_ahead: bool):
    """
    Calculate approximate wait minutes and estimated visit time using the
    appointment's saved session_avg_minutes snapshot.
    Before the session starts, estimate from session_start_time.
    """
    now = timezone.localtime()
    avg_min = appt.session_avg_minutes or appt.doctor.avg_minutes_per_patient or 10
    wait_count = waiting_ahead + (1 if in_cabin_ahead else 0)
    est_wait = wait_count * avg_min

    base_dt = now
    if appt.session_start_time:
        tz = timezone.get_current_timezone()
        start_dt = timezone.make_aware(
            datetime.combine(appt.session_date, appt.session_start_time), tz
        )
        if now < start_dt:
            base_dt = start_dt

    est_visit_time = base_dt + timedelta(minutes=est_wait)
    return est_wait, est_visit_time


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


def home_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = Doctor.objects.filter(clinic=clinic, is_active=True) if clinic else []
    return render(request, "home.html", {"clinic": clinic, "doctors": doctors})


@login_required
def book_token_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = list(Doctor.objects.filter(clinic=clinic, is_active=True)) if clinic else []
    family_members = FamilyMember.objects.filter(owner=request.user).order_by("created_at")
    today = timezone.localdate()
    max_date = today + timedelta(days=14)

    req_doctor_id = request.POST.get("doctor_id") or request.GET.get("doctor_id")
    selected_doctor = (
        next((d for d in doctors if str(d.pk) == str(req_doctor_id)), None)
        if req_doctor_id
        else (doctors[0] if doctors else None)
    )

    req_date_str = request.POST.get("date") or request.GET.get("date") or today.isoformat()
    try:
        selected_date = date.fromisoformat(req_date_str)
    except ValueError:
        selected_date = today

    if selected_date < today or selected_date > max_date:
        selected_date = today

    available_sessions = (
        get_bookable_sessions_for_date(clinic, selected_doctor, selected_date)
        if (clinic and selected_doctor and not selected_doctor.on_leave)
        else []
    )

    if request.method == "POST":
        family_id = request.POST.get("family_member_id")
        new_name = request.POST.get("new_member_name", "").strip()
        new_age = request.POST.get("new_member_age", "").strip()
        new_gender = request.POST.get("new_member_gender", "M")
        session_key = request.POST.get("session_key", "").strip()
        reason = request.POST.get("reason", "").strip()

        if not selected_doctor:
            messages.error(request, "Please select a valid doctor.")
            return redirect("clinics:book_token")

        if selected_doctor.on_leave:
            messages.error(request, f"{selected_doctor.name} is currently on leave.")
            return redirect(f"{reverse('clinics:book_token')}?doctor_id={selected_doctor.pk}&date={selected_date.isoformat()}")

        session_info = next((s for s in available_sessions if s["session_key"] == session_key), None)
        if not session_info:
            messages.error(request, "Selected session is no longer available. Please choose another session.")
            return redirect(f"{reverse('clinics:book_token')}?doctor_id={selected_doctor.pk}&date={selected_date.isoformat()}")

        if family_id == "new" or not family_id:
            if not new_name or not new_age.isdigit():
                messages.error(request, "Please enter patient name and valid age.")
                return redirect(f"{reverse('clinics:book_token')}?doctor_id={selected_doctor.pk}&date={selected_date.isoformat()}")
            member = FamilyMember.objects.create(
                owner=request.user,
                name=new_name.title(),
                age=int(new_age),
                gender=new_gender,
                relation="Self" if not family_members.exists() else "Family",
            )
        else:
            member = get_object_or_404(FamilyMember, pk=family_id, owner=request.user)

        try:
            appt = create_appointment_atomic(
                clinic=clinic,
                doctor=selected_doctor,
                patient_account=request.user,
                family_member=member,
                appt_date=selected_date,
                session_info=session_info,
                reason_for_visit=reason,
            )
            messages.success(
                request,
                f"Booked! Token #{appt.token_number} for {member.name} with {selected_doctor.name} "
                f"({appt.session_name}) on {selected_date.strftime('%b %d, %Y')}.",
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
            "selected_doctor": selected_doctor,
            "selected_date": selected_date.isoformat(),
            "available_sessions": available_sessions,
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
        .order_by("-session_date", "-token_number")
    )

    has_active_today = False
    active_items = []
    history_items = []

    for appt in appointments:
        is_today = appt.session_date == today
        is_future = appt.session_date > today
        is_overnight_active = (
            appt.session_date == (today - timedelta(days=1))
            and appt.status in ACTIVE_STATUSES
        )
        is_active = (is_today or is_future or is_overnight_active) and appt.status in ACTIVE_STATUSES

        current_token = None
        people_ahead = None
        est_wait = None
        est_visit_time = None
        in_cabin_ahead = False

        if is_active:
            has_active_today = has_active_today or is_today or is_overnight_active
            current_called = (
                Appointment.objects.filter(
                    clinic=appt.clinic,
                    doctor=appt.doctor,
                    session_date=appt.session_date,
                    session_key=appt.session_key,
                    status=Appointment.STATUS_CALLED,
                )
                .order_by("token_number")
                .first()
            )
            current_token = current_called.token_number if current_called else None

            if appt.status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN):
                waiting_list = list(
                    Appointment.objects.filter(
                        clinic=appt.clinic,
                        doctor=appt.doctor,
                        session_date=appt.session_date,
                        session_key=appt.session_key,
                        status__in=[Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN],
                    ).only("pk", "priority", "status", "token_number")
                )
                waiting_list.sort(key=_queue_sort_key)

                waiting_ahead = 0
                for a in waiting_list:
                    if a.pk == appt.pk:
                        break
                    waiting_ahead += 1

                people_ahead = waiting_ahead
                in_cabin_ahead = current_called is not None
                est_wait, est_visit_time = _estimate_wait_and_time(appt, waiting_ahead, in_cabin_ahead)

        item = {
            "appt": appt,
            "is_today": is_today or is_overnight_active,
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
        session_key = request.POST.get("session_key", "").strip()
        try:
            new_date = date.fromisoformat(new_date_str)
        except ValueError:
            messages.error(request, "Invalid date.")
            return redirect("clinics:reschedule", pk=pk)

        if new_date < today or new_date > max_date:
            messages.error(request, "Please select today or a date within 14 days.")
            return redirect("clinics:reschedule", pk=pk)

        available = get_bookable_sessions_for_date(old_appt.clinic, old_appt.doctor, new_date)
        session_info = next((s for s in available if s["session_key"] == session_key), None) if session_key else (available[0] if available else None)
        if not session_info:
            messages.error(request, "Doctor not available on this date.")
            return redirect("clinics:reschedule", pk=pk)

        try:
            new_appt = create_appointment_atomic(
                clinic=old_appt.clinic,
                doctor=old_appt.doctor,
                patient_account=request.user,
                family_member=old_appt.family_member,
                appt_date=new_date,
                session_info=session_info,
                reason_for_visit=old_appt.reason_for_visit,
            )
            old_appt.status = Appointment.STATUS_CANCELLED
            old_appt.save(update_fields=["status"])
            messages.success(
                request,
                f"Rescheduled! New Token #{new_appt.token_number} ({new_appt.session_name}) on {new_date.strftime('%b %d, %Y')}.",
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


# ---------------- RECEPTIONIST & DOCTOR QUEUE (SESSION-AWARE) ---------------- #

@receptionist_required
def reception_queue_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    doctors = list(Doctor.objects.filter(clinic=clinic, is_active=True)) if clinic else []
    selected_doctor_id = request.GET.get("doctor")
    doctor = (
        next((d for d in doctors if str(d.pk) == str(selected_doctor_id)), None)
        if selected_doctor_id
        else (doctors[0] if doctors else None)
    )

    active_filter = request.GET.get("filter", "").strip().lower()
    if active_filter not in ("waiting", "completed", "cancelled", "paid"):
        active_filter = ""

    tabs = []
    selected_tab = None
    queue_items = []
    active_items = []
    done_items = []
    current_called = None
    next_waiting = None

    login_url = request.build_absolute_uri(reverse("accounts:patient_login"))
    my_tokens_login_url = f"{login_url}?next={quote(reverse('clinics:my_tokens'))}"
    if doctor:
        tabs, default_tab = _get_active_session_tabs(clinic, doctor, ref_date=today)
        req_skey = request.GET.get("session_key")
        req_sdate = request.GET.get("session_date")
        if req_skey and req_sdate:
            selected_tab = next(
                (t for t in tabs if t["session_key"] == req_skey and t["session_date"].isoformat() == req_sdate),
                default_tab,
            )
        else:
            selected_tab = default_tab

        if selected_tab:
            all_qs = (
                Appointment.objects.filter(
                    clinic=clinic,
                    doctor=doctor,
                    session_date=selected_tab["session_date"],
                    session_key=selected_tab["session_key"],
                )
                .select_related("family_member", "patient_account", "payment", "visit")
                .prefetch_related("reports")
            )
        else:
            all_qs = (
                Appointment.objects.filter(clinic=clinic, doctor=doctor, session_date=today)
                .select_related("family_member", "patient_account", "payment", "visit")
                .prefetch_related("reports")
            )

        all_list = list(all_qs)
        current_called = next((a for a in sorted(all_list, key=_queue_sort_key) if a.status == Appointment.STATUS_CALLED), None)

        for appt in sorted(all_list, key=_queue_sort_key):
            phone = appt.patient_account.phone or ""
            wa_msg = (
                f"Hello {appt.family_member.name},\n"
                f"Your *Token #{appt.token_number}* at *{clinic.name}* with {doctor.name} "
                f"({appt.session_name}) is *{appt.get_status_display()}*.\n"
                f"Track live queue:\n{my_tokens_login_url}"
            )
            wa_link = _whatsapp_url(phone, wa_msg) if phone else ""

            report_links = _build_report_links(appt, request.user.pk)
            report_wa = ""
            if report_links:
                report_titles = ", ".join(r["title"] for r in report_links)
                rep_msg = (
                    f"Hello {appt.family_member.name},\n"
                    f"Your *{report_titles}* report from *{clinic.name}* (Token #{appt.token_number}) is ready.\n"
                    f"Log in to view or download it securely:\n{my_tokens_login_url}"
                )
                report_wa = _whatsapp_url(phone, rep_msg)

            followup_wa = ""
            visit = getattr(appt, "visit", None)
            if phone and visit and visit.follow_up_date:
                fu_msg = (
                    f"Reminder from *{clinic.name}*:\n"
                    f"{appt.family_member.name}'s follow-up with {doctor.name} is on "
                    f"*{visit.follow_up_date.strftime('%b %d, %Y')}*.\n"
                    f"Book token:\n{login_url}"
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
        Payment.objects.filter(appointment__clinic=clinic, appointment__session_date=today)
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
    completed_count = sum(1 for x in done_items if x["appt"].status == Appointment.STATUS_COMPLETED)
    cancelled_count = sum(
        1 for x in done_items if x["appt"].status in (Appointment.STATUS_CANCELLED, Appointment.STATUS_NO_SHOW)
    )

    filter_label = ""
    filtered_items = []
    if active_filter == "waiting":
        filter_label = "Waiting"
        filtered_items = [
            x for x in active_items
            if x["appt"].status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN)
        ]
    elif active_filter == "completed":
        filter_label = "Completed"
        filtered_items = [
            x for x in done_items
            if x["appt"].status == Appointment.STATUS_COMPLETED
        ]
    elif active_filter == "cancelled":
        filter_label = "Cancelled / No Show"
        filtered_items = [
            x for x in done_items
            if x["appt"].status in (Appointment.STATUS_CANCELLED, Appointment.STATUS_NO_SHOW)
        ]
    elif active_filter == "paid":
        filter_label = "Paid / Collected"
        filtered_items = [
            x for x in queue_items
            if x["payment"] is not None
        ]

    return render(
        request,
        "clinics/reception_queue.html",
        {
            "clinic": clinic,
            "doctors": doctors,
            "doctor": doctor,
            "session_tabs": tabs,
            "selected_tab": selected_tab,
            "today": today,
            "current_called": current_called,
            "next_waiting": next_waiting,
            "queue_items": queue_items,
            "active_items": active_items,
            "done_items": done_items,
            "active_filter": active_filter,
            "filter_label": filter_label,
            "filtered_items": filtered_items,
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
                session_date=appt.session_date,
                session_key=appt.session_key,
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
            f"Token #{appt.token_number} ({appt.session_name}) -> {appt.status}",
        )
        messages.success(request, f"Token #{appt.token_number} marked as {appt.get_status_display()}.")

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("clinics:reception_queue")


@receptionist_required
def walkin_book_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    doctors = list(Doctor.objects.filter(clinic=clinic, is_active=True)) if clinic else []
    today = timezone.localdate()
    sessions_by_doc = {
        str(d.pk): resolve_sessions_for_date(clinic, d, today, include_cancelled=False)
        for d in doctors
    }
    used_tokens = request.session.get("used_walkin_tokens", [])

    if request.method == "POST":
        submission_token = request.POST.get("submission_token", "").strip()
        confirm_duplicate = request.POST.get("confirm_duplicate") == "1"
        doctor_id = request.POST.get("doctor_id")
        session_key = request.POST.get("session_key", "").strip()
        name = request.POST.get("name", "").strip()
        age = request.POST.get("age", "").strip()
        gender = request.POST.get("gender", "M")
        phone = request.POST.get("phone", "").strip()
        reason = request.POST.get("reason", "").strip()
        priority = request.POST.get("priority", Appointment.PRIORITY_NORMAL)
        priority_reason = request.POST.get("priority_reason", "").strip()
        overlimit_reason = request.POST.get("overlimit_reason", "").strip()

        form_data = {
            "doctor_id": str(doctor_id or ""),
            "name": name,
            "age": age,
            "gender": gender,
            "phone": phone,
            "reason": reason,
            "priority": priority,
            "priority_reason": priority_reason,
        }

        if submission_token and submission_token in used_tokens:
            messages.info(
                request,
                "This walk-in form was already submitted. Please check the Reception Queue before adding another.",
            )
            return redirect("clinics:reception_queue")

        doctor = get_object_or_404(Doctor, pk=doctor_id, clinic=clinic, is_active=True)
        if not name or not age.isdigit():
            messages.error(request, "Please enter a valid patient name and age.")
            return render(
                request,
                "clinics/walkin_book.html",
                {
                    "clinic": clinic,
                    "doctors": doctors,
                    "today": today,
                    "sessions_by_doc": sessions_by_doc,
                    "submission_token": submission_token or uuid.uuid4().hex,
                    "form_data": form_data,
                },
            )

        if priority in (Appointment.PRIORITY_SENIOR, Appointment.PRIORITY_EMERGENCY) and not priority_reason:
            messages.error(request, "Please record a reason for Senior Citizen or Emergency priority.")
            return render(
                request,
                "clinics/walkin_book.html",
                {
                    "clinic": clinic,
                    "doctors": doctors,
                    "today": today,
                    "sessions_by_doc": sessions_by_doc,
                    "submission_token": submission_token or uuid.uuid4().hex,
                    "form_data": form_data,
                },
            )

        if not confirm_duplicate:
            cutoff = timezone.now() - timedelta(minutes=15)
            recent_dups = list(
                Appointment.objects.filter(
                    clinic=clinic,
                    session_date=today,
                    is_walkin=True,
                    status__in=ACTIVE_STATUSES,
                    created_at__gte=cutoff,
                    family_member__name__iexact=name.title(),
                    family_member__age=int(age),
                )
                .select_related("doctor", "family_member")
                .order_by("-created_at")
            )
            if recent_dups:
                return render(
                    request,
                    "clinics/walkin_book.html",
                    {
                        "clinic": clinic,
                        "doctors": doctors,
                        "today": today,
                        "sessions_by_doc": sessions_by_doc,
                        "submission_token": uuid.uuid4().hex,
                        "form_data": form_data,
                        "duplicate_matches": recent_dups,
                    },
                )

        all_today_sessions = resolve_sessions_for_date(clinic, doctor, today, include_cancelled=False)
        session_info = (
            next((s for s in all_today_sessions if s["session_key"] == session_key), None)
            if session_key
            else (all_today_sessions[0] if all_today_sessions else None)
        )
        if not session_info:
            messages.error(request, "Doctor not available on this date.")
            return render(
                request,
                "clinics/walkin_book.html",
                {
                    "clinic": clinic,
                    "doctors": doctors,
                    "today": today,
                    "sessions_by_doc": sessions_by_doc,
                    "submission_token": uuid.uuid4().hex,
                    "form_data": form_data,
                },
            )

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

        is_staff_override = request.user.role in (User.ROLE_RECEPTIONIST, User.ROLE_ADMIN) or request.user.is_superuser
        try:
            appt = create_appointment_atomic(
                clinic=clinic,
                doctor=doctor,
                patient_account=patient_user,
                family_member=member,
                appt_date=today,
                session_info=session_info,
                reason_for_visit=reason,
                priority=priority,
                priority_reason=priority_reason,
                is_walkin=True,
                allow_overlimit=is_staff_override and bool(overlimit_reason),
                overlimit_reason=overlimit_reason,
                actor=request.user,
            )
            appt.status = Appointment.STATUS_CHECKED_IN
            appt.save(update_fields=["status"])

            if submission_token:
                updated_tokens = (used_tokens + [submission_token])[-20:]
                request.session["used_walkin_tokens"] = updated_tokens
                request.session.modified = True

            _log_action(
                request,
                "walkin_created",
                "Appointment",
                appt.pk,
                f"Walk-in Token #{appt.token_number} ({priority}, {appt.session_name}) for {member.name}",
            )
            messages.success(request, f"Walk-in added! Token #{appt.token_number} for {member.name}.")
            return redirect("clinics:reception_queue")
        except (ValueError, RuntimeError) as exc:
            messages.error(request, str(exc))

    return render(
        request,
        "clinics/walkin_book.html",
        {
            "clinic": clinic,
            "doctors": doctors,
            "today": today,
            "sessions_by_doc": sessions_by_doc,
            "submission_token": uuid.uuid4().hex,
            "form_data": {},
        },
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

    tabs = []
    selected_tab = None
    queue = []
    if doctor:
        tabs, default_tab = _get_active_session_tabs(clinic, doctor, ref_date=today)
        req_skey = request.GET.get("session_key")
        req_sdate = request.GET.get("session_date")
        if req_skey and req_sdate:
            selected_tab = next(
                (t for t in tabs if t["session_key"] == req_skey and t["session_date"].isoformat() == req_sdate),
                default_tab,
            )
        else:
            selected_tab = default_tab

        if selected_tab:
            qs = (
                Appointment.objects.filter(
                    clinic=clinic,
                    doctor=doctor,
                    session_date=selected_tab["session_date"],
                    session_key=selected_tab["session_key"],
                )
                .exclude(status=Appointment.STATUS_CANCELLED)
                .select_related("family_member")
                .prefetch_related("reports")
            )
        else:
            qs = (
                Appointment.objects.filter(clinic=clinic, doctor=doctor, session_date=today)
                .exclude(status=Appointment.STATUS_CANCELLED)
                .select_related("family_member")
                .prefetch_related("reports")
            )
        queue = sorted(qs, key=_queue_sort_key)

    return render(
        request,
        "clinics/doctor_queue.html",
        {
            "clinic": clinic,
            "doctor": doctor,
            "session_tabs": tabs,
            "selected_tab": selected_tab,
            "today": today,
            "queue": queue,
        },
    )


@doctor_required
def visit_notes_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    appt = get_object_or_404(Appointment.objects.prefetch_related("reports"), pk=pk)
    visit, _ = Visit.objects.get_or_create(appointment=appt, defaults={"doctor": appt.doctor})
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


# ---------------- REPORTS, PAYMENTS, REFUNDS, RECEIPTS & FEEDBACK ---------------- #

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
                {"clinic": clinic, "appt": appt, "report_links": _build_report_links(appt, request.user.pk), "title_value": title_value},
            )

        ext = os.path.splitext(uploaded.name)[1].lower()
        if ext not in ALLOWED_REPORT_EXTS:
            messages.error(request, "Only PDF, JPG, JPEG, and PNG files are allowed.")
            return render(
                request,
                "clinics/upload_report.html",
                {"clinic": clinic, "appt": appt, "report_links": _build_report_links(appt, request.user.pk), "title_value": title_value},
            )

        if uploaded.size > MAX_REPORT_BYTES:
            messages.error(request, "File is too large. Maximum allowed size is 5 MB.")
            return render(
                request,
                "clinics/upload_report.html",
                {"clinic": clinic, "appt": appt, "report_links": _build_report_links(appt, request.user.pk), "title_value": title_value},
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
        {"clinic": clinic, "appt": appt, "report_links": _build_report_links(appt, request.user.pk), "title_value": title_value},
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
        User.ROLE_RECEPTIONIST, User.ROLE_DOCTOR, User.ROLE_ADMIN,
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
        _log_action(request, "payment_refunded", "Payment", payment.pk, f"{payment.receipt_number} | ₹{payment.amount} | {refund_mode}{ref_note}")
        messages.success(request, f"Refund recorded for Token #{appt.token_number} (₹{payment.amount} via {refund_mode.upper()}).")
    else:
        messages.info(request, f"Payment {payment.receipt_number} was already refunded.")

    return redirect("clinics:reception_queue")


@login_required
def receipt_view(request, pk):
    clinic = Clinic.objects.filter(is_active=True).first()
    payment = get_object_or_404(Payment, pk=pk)
    appt = payment.appointment
    is_staff = request.user.is_superuser or request.user.role in (
        User.ROLE_RECEPTIONIST, User.ROLE_DOCTOR, User.ROLE_ADMIN,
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


# ---------------- ADMIN ANALYTICS, CSV, TV DISPLAY & QR POSTER ---------------- #

@admin_required
def admin_dashboard_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    today_start = timezone.make_aware(datetime.combine(today, datetime.min.time()))
    today_end = today_start + timedelta(days=1)

    today_appts = Appointment.objects.filter(clinic=clinic, session_date=today) if clinic else Appointment.objects.none()
    stats = {
        "total_today": today_appts.count(),
        "completed_today": today_appts.filter(status=Appointment.STATUS_COMPLETED).count(),
        "waiting_today": today_appts.filter(status__in=[Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN]).count(),
        "cancelled_today": today_appts.filter(status=Appointment.STATUS_CANCELLED).count(),
        "no_show_today": today_appts.filter(status=Appointment.STATUS_NO_SHOW).count(),
        "walkin_today": today_appts.filter(is_walkin=True).count(),
    }

    today_payments = Payment.objects.filter(appointment__clinic=clinic, appointment__session_date=today) if clinic else Payment.objects.none()
    gross_total = today_payments.aggregate(total=Sum("amount"))["total"] or 0
    revenue_cash = today_payments.filter(mode="cash").aggregate(total=Sum("amount"))["total"] or 0
    revenue_upi = today_payments.filter(mode="upi").aggregate(total=Sum("amount"))["total"] or 0

    today_refunds = (
        Payment.objects.filter(appointment__clinic=clinic, refunded_at__gte=today_start, refunded_at__lt=today_end)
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
        cnt = Appointment.objects.filter(clinic=clinic, session_date=d).count() if clinic else 0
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
    writer.writerow(["Date", "Session", "Token", "Patient", "Age", "Gender", "Doctor", "Status", "Priority", "Walk-In", "Amount (INR)", "Mode", "Receipt No", "Refunded Amount", "Refund Mode", "Refund Ref", "Refunded At"])

    appts = (
        Appointment.objects.filter(clinic=clinic)
        .select_related("family_member", "doctor", "payment")
        .order_by("-session_date", "token_number")
    )
    for appt in appts:
        pay = getattr(appt, "payment", None)
        writer.writerow([
            appt.session_date,
            appt.session_name,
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

    tabs = []
    selected_tab = None
    current_called = None
    upcoming = []
    if doctor:
        tabs, selected_tab = _get_active_session_tabs(clinic, doctor, ref_date=today)
        if selected_tab:
            all_qs = list(
                Appointment.objects.filter(
                    clinic=clinic,
                    doctor=doctor,
                    session_date=selected_tab["session_date"],
                    session_key=selected_tab["session_key"],
                ).select_related("family_member")
            )
            current_called = next((a for a in sorted(all_qs, key=_queue_sort_key) if a.status == Appointment.STATUS_CALLED), None)
            upcoming = [a for a in sorted(all_qs, key=_queue_sort_key) if a.status in (Appointment.STATUS_BOOKED, Appointment.STATUS_CHECKED_IN)][:6]

    return render(
        request,
        "clinics/tv_display.html",
        {
            "clinic": clinic,
            "doctor": doctor,
            "session_tabs": tabs,
            "selected_tab": selected_tab,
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


# ---------------- PAYMENT COLLECTION REPORT (DOCTOR + DATE RANGE) ---------------- #

@staff_required([User.ROLE_ADMIN, User.ROLE_RECEPTIONIST, User.ROLE_DOCTOR])
def payment_report_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    today = timezone.localdate()
    is_doctor_only = (
        not request.user.is_superuser
        and request.user.role == User.ROLE_DOCTOR
    )

    doctors = (
        list(Doctor.objects.filter(clinic=clinic, is_active=True).order_by("name"))
        if clinic
        else []
    )

    locked_doctor = None
    selected_doctor = None
    if is_doctor_only:
        locked_doctor = Doctor.objects.filter(clinic=clinic, user=request.user).first()
        selected_doctor = locked_doctor
    else:
        req_doc_id = request.GET.get("doctor", "").strip()
        if req_doc_id:
            selected_doctor = next((d for d in doctors if str(d.pk) == req_doc_id), None)

    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()
    mode = request.GET.get("mode", "").strip().lower()
    if mode not in ("cash", "upi"):
        mode = ""

    try:
        start_date = date.fromisoformat(start_str) if start_str else today
    except ValueError:
        start_date = today

    try:
        end_date = date.fromisoformat(end_str) if end_str else today
    except ValueError:
        end_date = today

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    qs = (
        Payment.objects.filter(
            appointment__clinic=clinic,
            appointment__session_date__gte=start_date,
            appointment__session_date__lte=end_date,
        )
        .select_related(
            "appointment",
            "appointment__doctor",
            "appointment__family_member",
            "recorded_by",
        )
        .order_by("-appointment__session_date", "-created_at")
        if clinic
        else Payment.objects.none()
    )

    if is_doctor_only:
        if locked_doctor:
            qs = qs.filter(appointment__doctor=locked_doctor)
        else:
            qs = qs.none()
    elif selected_doctor:
        qs = qs.filter(appointment__doctor=selected_doctor)

    if mode:
        qs = qs.filter(mode=mode)

    payments = list(qs)

    gross_total = sum(p.amount for p in payments)
    cash_gross = sum(p.amount for p in payments if p.mode == "cash")
    upi_gross = sum(p.amount for p in payments if p.mode == "upi")

    refunded_total = sum(p.refunded_amount or 0 for p in payments if p.refunded_at)
    cash_refund = sum(
        p.refunded_amount or 0 for p in payments if p.refunded_at and p.refund_mode == "cash"
    )
    upi_refund = sum(
        p.refunded_amount or 0 for p in payments if p.refunded_at and p.refund_mode == "upi"
    )

    net_total = gross_total - refunded_total
    cash_net = cash_gross - cash_refund
    upi_net = upi_gross - upi_refund

    if request.GET.get("export") == "csv":
        doc_slug = selected_doctor.name.replace(" ", "_") if selected_doctor else "all_doctors"
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="payment_report_{doc_slug}_{start_date}_{end_date}.csv"'
        )
        writer = csv.writer(response)
        writer.writerow([
            "Date",
            "Receipt No",
            "Doctor",
            "Token",
            "Patient",
            "Amount (INR)",
            "Mode",
            "Status",
            "Refunded (INR)",
            "Refund Mode",
            "Refund Ref",
            "Recorded By",
        ])
        for p in payments:
            appt = p.appointment
            writer.writerow([
                appt.session_date,
                p.receipt_number,
                appt.doctor.name,
                appt.token_number,
                appt.family_member.name,
                p.amount,
                p.get_mode_display(),
                "Refunded" if p.refunded_at else "Paid",
                p.refunded_amount if p.refunded_at else "",
                p.get_refund_mode_display() if p.refunded_at else "",
                p.refund_reference if p.refunded_at else "",
                p.recorded_by.username if p.recorded_by else "",
            ])
        return response

    return render(
        request,
        "clinics/payment_report.html",
        {
            "clinic": clinic,
            "doctors": doctors,
            "selected_doctor": selected_doctor,
            "is_doctor_only": is_doctor_only,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "mode": mode,
            "payments": payments,
            "summary": {
                "count": len(payments),
                "gross": gross_total,
                "refunded": refunded_total,
                "net": net_total,
                "cash_net": cash_net,
                "upi_net": upi_net,
            },
        },
    )