from django.core.management.base import BaseCommand
from clinics.models import Appointment, DoctorSchedule, TokenCounter


class Command(BaseCommand):
    help = "Backfill existing DoctorSchedule, Appointment, and TokenCounter rows safely."

    def handle(self, *args, **options):
        # 1. Ensure existing schedules have non-empty name / max_tokens / avg_minutes
        for sched in DoctorSchedule.objects.select_related("doctor").all():
            changed = False
            if not sched.name:
                sched.name = "Morning" if sched.start_time.hour < 12 else ("Evening" if sched.start_time.hour < 17 else "Night")
                changed = True
            if not sched.max_tokens:
                sched.max_tokens = sched.doctor.daily_token_limit or 30
                changed = True
            if not sched.avg_minutes_per_patient:
                sched.avg_minutes_per_patient = sched.doctor.avg_minutes_per_patient or 10
                changed = True
            if changed:
                sched.save()

        # 2. Match old appointments to a weekday DoctorSchedule without touching token_number
        matched = 0
        unmatched = []
        for appt in Appointment.objects.select_related("doctor").all():
            appt.session_date = appt.date
            sched = (
                DoctorSchedule.objects.filter(
                    doctor=appt.doctor,
                    day_of_week=appt.date.weekday(),
                )
                .order_by("start_time")
                .first()
            )
            if sched:
                appt.session = sched
                appt.session_key = sched.session_key()
                appt.session_name = sched.name
                appt.session_start_time = sched.start_time
                appt.session_end_time = sched.end_time
                appt.session_avg_minutes = sched.avg_minutes_per_patient
                appt.save(
                    update_fields=[
                        "session_date",
                        "session",
                        "session_key",
                        "session_name",
                        "session_start_time",
                        "session_end_time",
                        "session_avg_minutes",
                    ]
                )
                matched += 1
            else:
                appt.session_key = "legacy"
                appt.session_name = "Legacy"
                appt.save(update_fields=["session_date", "session_key", "session_name"])
                unmatched.append(
                    f"Appt ID={appt.pk} | Token #{appt.token_number} | {appt.doctor.name} | {appt.date}"
                )

        self.stdout.write(self.style.SUCCESS(f"Matched appointments: {matched}"))
        if unmatched:
            self.stdout.write(self.style.WARNING(f"Unmatched appointments ({len(unmatched)}):"))
            for row in unmatched:
                self.stdout.write(f"  - {row}")