from datetime import time
from django.core.management.base import BaseCommand
from clinics.models import Clinic, Doctor, DoctorSchedule


class Command(BaseCommand):
    help = "Seed sample City Clinic data (Dr. Mehta, Ahmedabad)"

    def handle(self, *args, **options):
        clinic, _ = Clinic.objects.get_or_create(
            name="City Clinic",
            defaults={
                "city": "Ahmedabad",
                "address": "101, Main Road, Navrangpura, Ahmedabad",
                "phone": "+91 9876543210",
                "primary_color": "#FFC107",
                "secondary_color": "#111111",
            },
        )
        doctor, _ = Doctor.objects.get_or_create(
            clinic=clinic,
            name="Dr. Mehta",
            defaults={
                "specialization": "General Physician",
                "consultation_fee": 300,
                "daily_token_limit": 50,
                "avg_minutes_per_patient": 10,
            },
        )
        for day in range(6):  # Mon–Sat
            DoctorSchedule.objects.get_or_create(
                doctor=doctor,
                day_of_week=day,
                defaults={
                    "start_time": time(9, 30),
                    "end_time": time(13, 30),
                },
            )
        self.stdout.write(self.style.SUCCESS("Seeded City Clinic & Dr. Mehta successfully!"))