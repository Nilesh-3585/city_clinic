from datetime import datetime, timedelta
from django.db import IntegrityError
from django.db.models import F
from django.utils import timezone
from .models import (
    ActivityLog,
    Appointment,
    Clinic,
    Doctor,
    DoctorSchedule,
    FamilyMember,
    ScheduleOverride,
    TokenCounter,
)

ACTIVE_STATUSES = (
    Appointment.STATUS_BOOKED,
    Appointment.STATUS_CHECKED_IN,
    Appointment.STATUS_CALLED,
    Appointment.STATUS_SKIPPED,
)


def _aware_dt(target_date, t):
    """Combine a date and time into a timezone-aware datetime in the active TZ (Asia/Kolkata)."""
    tz = timezone.get_current_timezone()
    return timezone.make_aware(datetime.combine(target_date, t), tz)


def resolve_sessions_for_date(clinic: Clinic, doctor: Doctor, target_date, include_cancelled: bool = False):
    """
    Resolve all effective sessions for a doctor on a given session_date
    from DoctorSchedule + ScheduleOverride (no hardcoded defaults).
    """
    now = timezone.localtime()
    base_qs = DoctorSchedule.objects.filter(
        doctor=doctor,
        day_of_week=target_date.weekday(),
        is_active=True,
        is_holiday=False,
    ).order_by("start_time")

    overrides = list(ScheduleOverride.objects.filter(doctor=doctor, date=target_date))
    cancelled_map = {
        o.base_schedule_id: o for o in overrides if o.override_type == ScheduleOverride.TYPE_CANCEL
    }
    modified_map = {
        o.base_schedule_id: o for o in overrides if o.override_type == ScheduleOverride.TYPE_MODIFY
    }
    extra_list = [o for o in overrides if o.override_type == ScheduleOverride.TYPE_EXTRA]

    sessions = []

    def _build_entry(session_key, name, start_time, end_time, max_tokens, avg_minutes,
                     base_schedule=None, override_obj=None, is_cancelled=False):
        start_dt = _aware_dt(target_date, start_time)
        end_dt = _aware_dt(target_date, end_time)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)

        booked_count = (
            Appointment.objects.filter(
                clinic=clinic,
                doctor=doctor,
                session_date=target_date,
                session_key=session_key,
            )
            .exclude(status=Appointment.STATUS_CANCELLED)
            .count()
        )
        waiting_count = Appointment.objects.filter(
            clinic=clinic,
            doctor=doctor,
            session_date=target_date,
            session_key=session_key,
            status__in=ACTIVE_STATUSES,
        ).count()

        is_ended = now >= end_dt
        is_running = start_dt <= now < end_dt
        is_full = booked_count >= max_tokens

        return {
            "session_key": session_key,
            "session_date": target_date,
            "name": name or "Session",
            "start_time": start_time,
            "end_time": end_time,
            "start_dt": start_dt,
            "end_dt": end_dt,
            "is_overnight": end_time < start_time,
            "max_tokens": max_tokens,
            "avg_minutes": avg_minutes,
            "booked_count": booked_count,
            "waiting_count": waiting_count,
            "remaining": max(0, max_tokens - booked_count),
            "is_full": is_full,
            "is_cancelled": is_cancelled,
            "is_ended": is_ended,
            "is_running": is_running,
            "base_schedule": base_schedule,
            "override": override_obj,
        }

    for sched in base_qs:
        cancel_ovr = cancelled_map.get(sched.pk)
        if cancel_ovr and not include_cancelled:
            continue
        mod = modified_map.get(sched.pk)
        s_name = (mod.name if (mod and mod.name) else sched.name) or "Session"
        s_start = mod.start_time if (mod and mod.start_time) else sched.start_time
        s_end = mod.end_time if (mod and mod.end_time) else sched.end_time
        s_max = mod.max_tokens if (mod and mod.max_tokens) else sched.max_tokens
        s_avg = mod.avg_minutes_per_patient if (mod and mod.avg_minutes_per_patient) else sched.avg_minutes_per_patient

        sessions.append(
            _build_entry(
                session_key=sched.session_key(),
                name=s_name,
                start_time=s_start,
                end_time=s_end,
                max_tokens=s_max,
                avg_minutes=s_avg,
                base_schedule=sched,
                override_obj=mod or cancel_ovr,
                is_cancelled=bool(cancel_ovr),
            )
        )

    for ovr in extra_list:
        if not (ovr.start_time and ovr.end_time):
            continue
        sessions.append(
            _build_entry(
                session_key=ovr.session_key(),
                name=ovr.name or "Extra Session",
                start_time=ovr.start_time,
                end_time=ovr.end_time,
                max_tokens=ovr.max_tokens or 30,
                avg_minutes=ovr.avg_minutes_per_patient or 10,
                base_schedule=None,
                override_obj=ovr,
                is_cancelled=False,
            )
        )

    sessions.sort(key=lambda s: s["start_dt"])
    return sessions


def get_bookable_sessions_for_date(clinic: Clinic, doctor: Doctor, target_date):
    """Return sessions available for patient booking (hide cancelled, ended, and full)."""
    all_sessions = resolve_sessions_for_date(clinic, doctor, target_date, include_cancelled=False)
    return [s for s in all_sessions if not s["is_ended"] and not s["is_full"]]


def allocate_next_token(clinic: Clinic, doctor: Doctor, session_date, session_key: str) -> int:
    """
    Atomically increments the counter for (clinic, doctor, session_date, session_key)
    so two simultaneous bookings cannot get the same token number.
    """
    counter, _ = TokenCounter.objects.get_or_create(
        clinic=clinic,
        doctor=doctor,
        session_date=session_date,
        session_key=session_key,
        defaults={"last_token": 0},
    )
    TokenCounter.objects.filter(pk=counter.pk).update(last_token=F("last_token") + 1)
    counter.refresh_from_db(fields=["last_token"])
    return counter.last_token


def create_appointment_atomic(
    clinic: Clinic,
    doctor: Doctor,
    patient_account,
    family_member: FamilyMember,
    appt_date,
    session_info: dict = None,
    reason_for_visit: str = "",
    priority: str = Appointment.PRIORITY_NORMAL,
    priority_reason: str = "",
    is_walkin: bool = False,
    allow_overlimit: bool = False,
    overlimit_reason: str = "",
    actor=None,
) -> Appointment:
    """
    Create an appointment atomically within a resolved session.
    Enforces duplicate active booking prevention and per-session token limits.
    """
    if session_info is None:
        available = get_bookable_sessions_for_date(clinic, doctor, appt_date)
        if not available:
            raise ValueError("Doctor not available on this date.")
        session_info = available[0]

    session_key = session_info["session_key"]
    session_date = session_info["session_date"]
    max_tokens = session_info["max_tokens"]

    # Block duplicate active booking for the same person, doctor, session_date, and session
    dup = (
        Appointment.objects.filter(
            clinic=clinic,
            doctor=doctor,
            session_date=session_date,
            session_key=session_key,
            family_member=family_member,
            status__in=ACTIVE_STATUSES,
        )
        .first()
    )
    if dup:
        raise ValueError(
            f"An active token (#{dup.token_number}) already exists for "
            f"{family_member.name} with {doctor.name} on {session_date} ({dup.session_name})."
        )

    # Check session token limit
    active_count = (
        Appointment.objects.filter(
            clinic=clinic,
            doctor=doctor,
            session_date=session_date,
            session_key=session_key,
        )
        .exclude(status=Appointment.STATUS_CANCELLED)
        .count()
    )
    if active_count >= max_tokens:
        if not allow_overlimit:
            raise ValueError(
                f"Session '{session_info['name']}' is full ({max_tokens} tokens max) on {session_date}."
            )
        if not (overlimit_reason or "").strip():
            raise ValueError("A reason is required to exceed the session token limit.")

    for _ in range(5):
        token_num = allocate_next_token(clinic, doctor, session_date, session_key)
        try:
            appt = Appointment.objects.create(
                clinic=clinic,
                doctor=doctor,
                patient_account=patient_account,
                family_member=family_member,
                date=session_date,
                session_date=session_date,
                session=session_info.get("base_schedule"),
                session_override=session_info.get("override"),
                session_key=session_key,
                session_name=session_info["name"],
                session_start_time=session_info["start_time"],
                session_end_time=session_info["end_time"],
                session_avg_minutes=session_info["avg_minutes"],
                token_number=token_num,
                reason_for_visit=reason_for_visit,
                priority=priority,
                priority_reason=priority_reason,
                is_walkin=is_walkin,
            )
            if active_count >= max_tokens and allow_overlimit:
                ActivityLog.objects.create(
                    actor=actor,
                    action="overlimit_booking",
                    target_model="Appointment",
                    target_id=str(appt.pk),
                    details=(
                        f"Token #{token_num} exceeded limit {max_tokens} for "
                        f"{doctor.name} ({session_date} {session_info['name']}). "
                        f"Reason: {overlimit_reason.strip()}"
                    ),
                )
            return appt
        except IntegrityError:
            continue

    raise RuntimeError("Could not allocate a unique token. Please try again.")