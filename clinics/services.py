from django.db import IntegrityError
from django.db.models import F
from .models import Appointment, Clinic, Doctor, FamilyMember, TokenCounter


def allocate_next_token(clinic: Clinic, doctor: Doctor, appt_date) -> int:
    """
    Atomically increments the counter for (clinic, doctor, date)
    so two simultaneous bookings can never get the same token number.
    """
    counter, _ = TokenCounter.objects.get_or_create(
        clinic=clinic,
        doctor=doctor,
        date=appt_date,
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
    reason_for_visit: str = "",
    priority: str = Appointment.PRIORITY_NORMAL,
    priority_reason: str = "",
    is_walkin: bool = False,
) -> Appointment:
    active_count = Appointment.objects.filter(
        clinic=clinic, doctor=doctor, date=appt_date
    ).exclude(status=Appointment.STATUS_CANCELLED).count()
    if active_count >= doctor.daily_token_limit:
        raise ValueError(f"Daily token limit ({doctor.daily_token_limit}) reached for {appt_date}.")

    for _ in range(5):
        token_num = allocate_next_token(clinic, doctor, appt_date)
        try:
            return Appointment.objects.create(
                clinic=clinic,
                doctor=doctor,
                patient_account=patient_account,
                family_member=family_member,
                date=appt_date,
                token_number=token_num,
                reason_for_visit=reason_for_visit,
                priority=priority,
                priority_reason=priority_reason,
                is_walkin=is_walkin,
            )
        except IntegrityError:
            continue

    raise RuntimeError("Could not allocate a unique token. Please try again.")