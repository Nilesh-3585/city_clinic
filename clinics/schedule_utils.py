from datetime import time
from django.core.exceptions import ValidationError

MINUTES_IN_DAY = 24 * 60
MINUTES_IN_WEEK = 7 * MINUTES_IN_DAY


def _time_to_minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def expand_weekly_intervals(day_of_week: int, start_time: time, end_time: time):
    """
    Convert a weekly session into one or two intervals within [0, 10080)
    so overnight sessions (including Sunday night -> Monday morning) can be
    compared accurately for overlaps.
    """
    start_m = day_of_week * MINUTES_IN_DAY + _time_to_minutes(start_time)
    end_m = day_of_week * MINUTES_IN_DAY + _time_to_minutes(end_time)
    if end_m <= start_m:
        # Overnight: crosses midnight into the next day
        end_m += MINUTES_IN_DAY

    if end_m <= MINUTES_IN_WEEK:
        return [(start_m, end_m)]
    # Wraps from Sunday into Monday
    return [(start_m, MINUTES_IN_WEEK), (0, end_m - MINUTES_IN_WEEK)]


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return max(a_start, b_start) < min(a_end, b_end)


def validate_weekly_schedule_no_overlap(
    doctor,
    day_of_week: int,
    start_time: time,
    end_time: time,
    exclude_pk=None,
):
    """Validate a single DoctorSchedule row against existing active schedules."""
    from .models import DoctorSchedule

    if start_time == end_time:
        raise ValidationError("Start time and end time cannot be the same.")

    new_intervals = expand_weekly_intervals(day_of_week, start_time, end_time)
    qs = DoctorSchedule.objects.filter(doctor=doctor, is_active=True)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)

    for existing in qs:
        existing_intervals = expand_weekly_intervals(
            existing.day_of_week, existing.start_time, existing.end_time
        )
        for ns, ne in new_intervals:
            for es, ee in existing_intervals:
                if intervals_overlap(ns, ne, es, ee):
                    raise ValidationError(
                        f"Overlaps with {existing.get_day_of_week_display()} "
                        f"'{existing.name}' ({existing.start_time.strftime('%H:%M')}-"
                        f"{existing.end_time.strftime('%H:%M')})."
                    )


def validate_weekly_schedule_rows(rows):
    """
    Validate all submitted rows for a doctor's entire week in memory.

    Each item in `rows` is a dict containing:
      - day_of_week (int 0..6)
      - row_index (int)
      - id (str or None)
      - name (str)
      - start_time (time)
      - end_time (time)
      - max_tokens (int)
      - avg_minutes_per_patient (int)
      - is_active (bool)

    Returns a list of error dicts: {"day_of_week": d, "row_index": i, "message": "..."}
    """
    errors = []
    active_intervals = []
    day_names = {
        0: "Monday",
        1: "Tuesday",
        2: "Wednesday",
        3: "Thursday",
        4: "Friday",
        5: "Saturday",
        6: "Sunday",
    }

    for row in rows:
        d = row["day_of_week"]
        idx = row["row_index"]
        st = row["start_time"]
        et = row["end_time"]

        if st == et:
            errors.append(
                {
                    "day_of_week": d,
                    "row_index": idx,
                    "message": "Start time and end time cannot be the same.",
                }
            )
            continue

        if row["max_tokens"] <= 0:
            errors.append(
                {
                    "day_of_week": d,
                    "row_index": idx,
                    "message": "Max tokens must be a positive number.",
                }
            )

        if row["avg_minutes_per_patient"] <= 0:
            errors.append(
                {
                    "day_of_week": d,
                    "row_index": idx,
                    "message": "Minutes per patient must be a positive number.",
                }
            )

        if not row["is_active"]:
            continue

        new_intervals = expand_weekly_intervals(d, st, et)
        for prev_row, prev_intervals in active_intervals:
            found_overlap = False
            for ns, ne in new_intervals:
                for ps, pe in prev_intervals:
                    if intervals_overlap(ns, ne, ps, pe):
                        found_overlap = True
                        break
                if found_overlap:
                    break
            if found_overlap:
                msg = (
                    f"Overlaps with {day_names[prev_row['day_of_week']]} "
                    f"'{prev_row['name']}' ({prev_row['start_time'].strftime('%H:%M')}-"
                    f"{prev_row['end_time'].strftime('%H:%M')})."
                )
                errors.append({"day_of_week": d, "row_index": idx, "message": msg})
                break

        active_intervals.append((row, new_intervals))

    return errors