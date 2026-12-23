from datetime import time, timedelta
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from accounts.models import User
from .models import Appointment, Clinic, Doctor, DoctorSchedule, FamilyMember, ScheduleOverride
from .schedule_utils import validate_weekly_schedule_no_overlap
from .services import (
    create_appointment_atomic,
    get_bookable_sessions_for_date,
    resolve_sessions_for_date,
)


class SessionScheduleTests(TestCase):
    def setUp(self):
        self.clinic = Clinic.objects.create(name="City Clinic", city="Ahmedabad")
        self.doctor = Doctor.objects.create(
            clinic=self.clinic, name="Dr. Mehta", consultation_fee=300
        )
        self.user = User.objects.create(
            username="p_test", phone="+919876543210", role=User.ROLE_PATIENT
        )
        self.member = FamilyMember.objects.create(
            owner=self.user, name="Kiran Patel", age=30, gender="M", relation="Self"
        )

    def test_morning_and_evening_same_day(self):
        today = timezone.localdate()
        DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=today.weekday(),
            name="Morning",
            start_time=time(9, 0),
            end_time=time(13, 0),
            max_tokens=20,
            avg_minutes_per_patient=10,
        )
        DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=today.weekday(),
            name="Evening",
            start_time=time(17, 0),
            end_time=time(21, 0),
            max_tokens=20,
            avg_minutes_per_patient=12,
        )
        sessions = resolve_sessions_for_date(self.clinic, self.doctor, today)
        self.assertEqual(len(sessions), 2)
        self.assertEqual([s["name"] for s in sessions], ["Morning", "Evening"])

    def test_reject_equal_times_and_overlap(self):
        with self.assertRaises(ValidationError):
            validate_weekly_schedule_no_overlap(self.doctor, 0, time(10, 0), time(10, 0))

        DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=0,
            name="Morning",
            start_time=time(9, 0),
            end_time=time(13, 0),
            max_tokens=20,
            avg_minutes_per_patient=10,
        )
        with self.assertRaises(ValidationError):
            validate_weekly_schedule_no_overlap(self.doctor, 0, time(12, 0), time(15, 0))

    def test_overnight_sunday_into_monday_overlap(self):
        DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=6,
            name="Sunday Night",
            start_time=time(22, 0),
            end_time=time(2, 0),
            max_tokens=15,
            avg_minutes_per_patient=10,
        )
        # Monday 01:00-03:00 overlaps Sunday 22:00-02:00
        with self.assertRaises(ValidationError):
            validate_weekly_schedule_no_overlap(self.doctor, 0, time(1, 0), time(3, 0))

    def test_cancelled_override_hides_session(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        sched = DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=tomorrow.weekday(),
            name="Morning",
            start_time=time(9, 0),
            end_time=time(13, 0),
            max_tokens=10,
            avg_minutes_per_patient=10,
        )
        ScheduleOverride.objects.create(
            clinic=self.clinic,
            doctor=self.doctor,
            date=tomorrow,
            base_schedule=sched,
            override_type=ScheduleOverride.TYPE_CANCEL,
            reason="Leave",
        )
        available = get_bookable_sessions_for_date(self.clinic, self.doctor, tomorrow)
        self.assertEqual(len(available), 0)

    def test_full_session_blocks_patient_booking(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=tomorrow.weekday(),
            name="Morning",
            start_time=time(9, 0),
            end_time=time(13, 0),
            max_tokens=1,
            avg_minutes_per_patient=10,
        )
        sessions = get_bookable_sessions_for_date(self.clinic, self.doctor, tomorrow)
        create_appointment_atomic(
            clinic=self.clinic,
            doctor=self.doctor,
            patient_account=self.user,
            family_member=self.member,
            appt_date=tomorrow,
            session_info=sessions[0],
        )
        member2 = FamilyMember.objects.create(
            owner=self.user, name="Vijay Patel", age=32, gender="M", relation="Brother"
        )
        with self.assertRaises(ValueError):
            create_appointment_atomic(
                clinic=self.clinic,
                doctor=self.doctor,
                patient_account=self.user,
                family_member=member2,
                appt_date=tomorrow,
                session_info=sessions[0],
            )