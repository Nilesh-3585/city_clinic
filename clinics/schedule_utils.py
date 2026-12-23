from datetime import timedelta
from urllib.parse import quote
from django.core.exceptions import ValidationError
from django.utils import timezone
from .models import Appointment, DoctorSchedule, ScheduleOverride

WEEK_MINUTES = 7 * 24 * 60  # 10,080 minutes

ACTIVE_STATUSES = (
    Appointment.STATUS_BOOKED,
    Appointment.STATUS_CHECKED_IN,
    Appointment.STATUS_CALLED,
    Appointment.STATUS_SKIPPED,
)


def _time_to_minutes(t) -> int:
    return t.hour * 60 + t.minute


def _weekly_intervals(day_of_week: int, start_time, end_time):
    """
    Convert a weekly schedule into one or two [start, end) intervals
    inside [0, 10080), properly wrapping Sunday night into Monday morning.
    """
    start = day_of_week * 1440 + _time_to_minutes(start_time)
    end = day_of_week * 1440 + _time_to_minutes(end_time)
    if end <= start:
        end += 1440  # overnight: ends the next day
    if end <= WEEK_MINUTES:
        return [(start, end)]
    return [(start, WEEK_MINUTES), (0, end - WEEK_MINUTES)]


def _intervals_overlap(a_list, b_list) -> bool:
    for a_start, a_end in a_list:
        for b_start, b_end in b_list:
            if a_start < b_end and b_start < a_end:
                return True
    return False


def validate_weekly_schedule_no_overlap(doctor, day_of_week, start_time, end_time, is_active=True, exclude_pk=None):
    if start_time == end_time:
        raise ValidationError("Start time and end time cannot be equal.")

    if not is_active:
        return

    new_intervals = _weekly_intervals(day_of_week, start_time, end_time)
    others = DoctorSchedule.objects.filter(
        doctor=doctor,
        is_active=True,
        is_holiday=False,
    )
    if exclude_pk:
        others = others.exclude(pk=exclude_pk)

    for other in others:
        other_intervals = _weekly_intervals(other.day_of_week, other.start_time, other.end_time)
        if _intervals_overlap(new_intervals, other_intervals):
            raise ValidationError(
                f"Overlaps with existing active session: {other.get_day_of_week_display()} "
                f"'{other.name}' ({other.start_time.strftime('%H:%M')}-{other.end_time.strftime('%H:%M')})."
            )


def _date_interval(target_date, start_time, end_time):
    """Return a timezone-aware-equivalent naive (start_dt, end_dt) tuple for date comparisons."""
    from datetime import datetime

    start_dt = datetime.combine(target_date, start_time)
    end_dt = datetime.combine(target_date, end_time)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def validate_override_no_overlap(override: ScheduleOverride):
    if override.override_type == ScheduleOverride.TYPE_CANCEL:
        return

    if not override.start_time or not override.end_time:
        raise ValidationError("Start time and end time are required for Modify and Extra sessions.")

    if override.start_time == override.end_time:
        raise ValidationError("Start time and end time cannot be equal.")

    new_start, new_end = _date_interval(override.date, override.start_time, override.end_time)

    # Check adjacent dates (previous day overnight, same day, next day)
    check_dates = [
        override.date - timedelta(days=1),
        override.date,
        override.date + timedelta(days=1),
    ]

    for d in check_dates:
        # Build effective sessions for date d
        base_qs = DoctorSchedule.objects.filter(
            doctor=override.doctor,
            day_of_week=d.weekday(),
            is_active=True,
            is_holiday=False,
        )
        overrides_on_d = list(
            ScheduleOverride.objects.filter(doctor=override.doctor, date=d).exclude(pk=override.pk)
        )
        cancelled_ids = {o.base_schedule_id for o in overrides_on_d if o.override_type == ScheduleOverride.TYPE_CANCEL}
        modified_map = {
            o.base_schedule_id: o for o in overrides_on_d if o.override_type == ScheduleOverride.TYPE_MODIFY
        }

        for sched in base_qs:
            if sched.pk in cancelled_ids:
                continue
            if override.override_type == ScheduleOverride.TYPE_MODIFY and override.base_schedule_id == sched.pk and d == override.date:
                continue
            mod = modified_map.get(sched.pk)
            s_time = mod.start_time if (mod and mod.start_time) else sched.start_time
            e_time = mod.end_time if (mod and mod.end_time) else sched.end_time
            s_dt, e_dt = _date_interval(d, s_time, e_time)
            if new_start < e_dt and s_dt < new_end:
                raise ValidationError(
                    f"Overlaps with session '{sched.name}' on {d} "
                    f"({s_time.strftime('%H:%M')}-{e_time.strftime('%H:%M')})."
                )

        for ovr in overrides_on_d:
            if ovr.override_type == ScheduleOverride.TYPE_EXTRA and ovr.start_time and ovr.end_time:
                s_dt, e_dt = _date_interval(d, ovr.start_time, ovr.end_time)
                if new_start < e_dt and s_dt < new_end:
                    raise ValidationError(
                        f"Overlaps with extra session '{ovr.name}' on {d} "
                        f"({ovr.start_time.strftime('%H:%M')}-{ovr.end_time.strftime('%H:%M')})."
                    )


def whatsapp_link(phone: str, message: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 10:
        digits = f"91{digits}"
    if digits:
        return f"https://wa.me/{digits}?text={quote(message)}"
    return f"https://wa.me/?text={quote(message)}"


def get_affected_upcoming_appointments(doctor, base_schedule=None, target_date=None):
    today = timezone.localdate()
    qs = Appointment.objects.filter(
        doctor=doctor,
        status__in=ACTIVE_STATUSES,
    ).select_related("family_member", "patient_account")
    if target_date:
        qs = qs.filter(session_date=target_date)
    else:
        qs = qs.filter(session_date__gte=today)
    if base_schedule:
        qs = qs.filter(session=base_schedule)
    return qs.order_by("session_date", "token_number")