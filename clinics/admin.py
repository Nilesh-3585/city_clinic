from django.contrib import admin
from .models import (
    Clinic, Doctor, DoctorSchedule, FamilyMember, TokenCounter,
    Appointment, Visit, Report, Payment, Feedback, ActivityLog,
)

admin.site.register(Clinic)
admin.site.register(Doctor)
admin.site.register(DoctorSchedule)
admin.site.register(FamilyMember)
admin.site.register(TokenCounter)
admin.site.register(Appointment)
admin.site.register(Visit)
admin.site.register(Report)
admin.site.register(Payment)
admin.site.register(Feedback)
admin.site.register(ActivityLog)