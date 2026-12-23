from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from .models import (
    Appointment,
    Clinic,
    Doctor,
    DoctorSchedule,
    FamilyMember,
    ScheduleOverride,
)
from .schedule_utils import (
    validate_weekly_schedule_no_overlap,
    validate_weekly_schedule_rows,
)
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


class WeeklyScheduleAdminTests(TestCase):
    def setUp(self):
        self.clinic = Clinic.objects.create(name="City Clinic", city="Ahmedabad")
        self.doctor = Doctor.objects.create(
            clinic=self.clinic, name="Dr. Keyur Patel", consultation_fee=400
        )
        self.admin_user = User.objects.create_user(
            username="sched_admin",
            phone="+919900000001",
            password="pass",
            is_staff=True,
        )
        add_perm = Permission.objects.get(codename="add_doctorschedule")
        chg_perm = Permission.objects.get(codename="change_doctorschedule")
        self.admin_user.user_permissions.add(add_perm, chg_perm)

        self.no_perm_staff = User.objects.create_user(
            username="viewer_staff",
            phone="+919900000002",
            password="pass",
            is_staff=True,
        )

        self.patient = User.objects.create(
            username="pat1", phone="+919876543211", role=User.ROLE_PATIENT
        )
        self.member = FamilyMember.objects.create(
            owner=self.patient, name="Ramesh Shah", age=45, gender="M", relation="Self"
        )

        self.client = Client()
        self.client.force_login(self.admin_user)
        self.url = reverse("admin:clinics_doctorschedule_set_weekly_doc", args=[self.doctor.pk])

    def _blank_week_payload(self):
        data = {"doctor_id": str(self.doctor.pk)}
        for d in range(7):
            data[f"day_{d}_id"] = [""]
            data[f"day_{d}_name"] = [""]
            data[f"day_{d}_start_time"] = [""]
            data[f"day_{d}_end_time"] = [""]
            data[f"day_{d}_max_tokens"] = [""]
            data[f"day_{d}_avg_minutes"] = [""]
            data[f"day_{d}_is_active"] = ["0"]
        return data

    def test_unauthorized_staff_gets_403(self):
        self.client.force_login(self.no_perm_staff)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 403)

    def test_save_full_week_with_blank_days_and_save_twice_no_duplicates(self):
        data = self._blank_week_payload()
        # Monday: two shifts
        data["day_0_id"] = ["", ""]
        data["day_0_name"] = ["Morning", "Evening"]
        data["day_0_start_time"] = ["09:00", "17:00"]
        data["day_0_end_time"] = ["13:00", "21:00"]
        data["day_0_max_tokens"] = ["20", "15"]
        data["day_0_avg_minutes"] = ["10", "12"]
        data["day_0_is_active"] = ["0", "1"]

        res = self.client.post(self.url, data)
        self.assertEqual(res.status_code, 302)
        saved = list(DoctorSchedule.objects.filter(doctor=self.doctor).order_by("start_time"))
        self.assertEqual(len(saved), 2)

        # Save twice using existing IDs -> no duplicates
        data["day_0_id"] = [str(saved[0].pk), str(saved[1].pk)]
        res2 = self.client.post(self.url, data)
        self.assertEqual(res2.status_code, 302)
        self.assertEqual(DoctorSchedule.objects.filter(doctor=self.doctor).count(), 2)

    def test_partial_row_rejected_nothing_saved(self):
        data = self._blank_week_payload()
        data["day_1_name"] = ["Half Filled"]
        data["day_1_start_time"] = ["10:00"]
        res = self.client.post(self.url, data)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Complete all fields")
        self.assertEqual(DoctorSchedule.objects.filter(doctor=self.doctor).count(), 0)

    def test_validate_weekly_rows_sunday_overnight_overlap(self):
        rows = [
            {
                "day_of_week": 6,
                "row_index": 0,
                "id": None,
                "name": "Sun Night",
                "start_time": time(22, 0),
                "end_time": time(2, 0),
                "max_tokens": 10,
                "avg_minutes_per_patient": 10,
                "is_active": True,
            },
            {
                "day_of_week": 0,
                "row_index": 0,
                "id": None,
                "name": "Mon Early",
                "start_time": time(1, 0),
                "end_time": time(3, 0),
                "max_tokens": 10,
                "avg_minutes_per_patient": 10,
                "is_active": True,
            },
        ]
        errors = validate_weekly_schedule_rows(rows)
        self.assertEqual(len(errors), 1)
        self.assertIn("Overlaps with Sunday", errors[0]["message"])

    def test_clearing_booked_session_requires_confirm_and_deactivates(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        sched = DoctorSchedule.objects.create(
            doctor=self.doctor,
            day_of_week=tomorrow.weekday(),
            name="Morning",
            start_time=time(9, 0),
            end_time=time(13, 0),
            max_tokens=10,
            avg_minutes_per_patient=10,
            is_active=True,
        )
        appt = Appointment.objects.create(
            clinic=self.clinic,
            doctor=self.doctor,
            patient_account=self.patient,
            family_member=self.member,
            session=sched,
            session_date=tomorrow,
            session_key=sched.session_key(),
            session_name=sched.name,
            token_number=1,
            status=Appointment.STATUS_BOOKED,
        )

        # Submit blank week (removing the booked session)
        data = self._blank_week_payload()
        res = self.client.post(self.url, data)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Confirmation required")
        self.assertContains(res, "Ramesh Shah")
        self.assertContains(res, "wa.me")

        # Confirm & save -> session is deactivated, NOT deleted; token unchanged
        data["confirm_affected"] = "1"
        res2 = self.client.post(self.url, data)
        self.assertEqual(res2.status_code, 302)
        sched.refresh_from_db()
        self.assertFalse(sched.is_active)
        appt.refresh_from_db()
        self.assertEqual(appt.token_number, 1)

    def test_forced_error_rolls_back_whole_week(self):
        data = self._blank_week_payload()
        data["day_0_id"] = ["", ""]
        data["day_0_name"] = ["Shift 1", "Shift 2"]
        data["day_0_start_time"] = ["09:00", "14:00"]
        data["day_0_end_time"] = ["12:00", "17:00"]
        data["day_0_max_tokens"] = ["10", "10"]
        data["day_0_avg_minutes"] = ["10", "10"]
        data["day_0_is_active"] = ["0", "1"]

        orig_create = DoctorSchedule.objects.create
        call_count = {"n": 0}

        def failing_create(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("Simulated mid-week save error")
            return orig_create(*args, **kwargs)

        with patch.object(DoctorSchedule.objects, "create", side_effect=failing_create):
            with self.assertRaises(RuntimeError):
                self.client.post(self.url, data)

        # Entire week rolled back
        self.assertEqual(DoctorSchedule.objects.filter(doctor=self.doctor).count(), 0)