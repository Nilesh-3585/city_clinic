import hashlib
import random
from datetime import timedelta
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone
from clinics.models import Clinic
from .models import OTPCode, User


def _hash_otp(phone: str, code: str) -> str:
    raw = f"{settings.SECRET_KEY}:{phone}:{code}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    return f"+{digits}" if digits else ""


def patient_login_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    if request.method == "POST":
        raw_phone = request.POST.get("phone", "").strip()
        consent = request.POST.get("consent") == "on"
        phone = _normalize_phone(raw_phone)

        if not phone or len(phone) < 12:
            messages.error(request, "Please enter a valid 10-digit mobile number.")
            return render(request, "accounts/patient_login.html", {"clinic": clinic})

        if not consent:
            messages.error(request, "Please accept the data consent to continue.")
            return render(request, "accounts/patient_login.html", {"clinic": clinic})

        # Rate limit: max 3 OTP requests in 10 minutes per phone
        ten_mins_ago = timezone.now() - timedelta(minutes=10)
        recent_count = OTPCode.objects.filter(phone=phone, created_at__gte=ten_mins_ago).count()
        if recent_count >= 3:
            messages.error(request, "Too many OTP requests. Please wait 10 minutes and try again.")
            return render(request, "accounts/patient_login.html", {"clinic": clinic})

        code = f"{random.randint(100000, 999999)}"
        OTPCode.objects.create(
            phone=phone,
            code_hash=_hash_otp(phone, code),
            expires_at=timezone.now() + timedelta(minutes=5),
        )

        request.session["otp_phone"] = phone
        request.session["otp_consent"] = True
        if settings.SHOW_TEST_OTP:
            request.session["dev_test_otp"] = code
            messages.info(request, f"TEST MODE — OTP: {code}")
        else:
            request.session.pop("dev_test_otp", None)

        return redirect("accounts:verify_otp")

    return render(request, "accounts/patient_login.html", {"clinic": clinic})


def verify_otp_view(request):
    phone = request.session.get("otp_phone")
    if not phone:
        return redirect("accounts:patient_login")

    dev_test_otp = request.session.get("dev_test_otp") if settings.SHOW_TEST_OTP else None

    if request.method == "POST":
        entered = request.POST.get("otp", "").strip()
        otp_obj = OTPCode.objects.filter(phone=phone, is_used=False).order_by("-created_at").first()

        if not otp_obj:
            messages.error(request, "No active OTP found. Please request a new one.")
            return redirect("accounts:patient_login")

        if otp_obj.is_expired():
            messages.error(request, "OTP has expired. Please request a new one.")
            return redirect("accounts:patient_login")

        if otp_obj.attempts >= 5:
            otp_obj.is_used = True
            otp_obj.save(update_fields=["is_used"])
            messages.error(request, "Too many wrong attempts. Please request a new OTP.")
            return redirect("accounts:patient_login")

        if _hash_otp(phone, entered) != otp_obj.code_hash:
            otp_obj.attempts += 1
            otp_obj.save(update_fields=["attempts"])
            remaining = max(0, 5 - otp_obj.attempts)
            messages.error(request, f"Incorrect OTP. {remaining} attempts left.")
            return render(
                request,
                "accounts/verify_otp.html",
                {"phone": phone, "dev_test_otp": dev_test_otp},
            )

        otp_obj.is_used = True
        otp_obj.save(update_fields=["is_used"])

        user, created = User.objects.get_or_create(
            phone=phone,
            defaults={
                "username": f"p_{phone.replace('+', '')}",
                "role": User.ROLE_PATIENT,
                "consent_accepted": True,
                "consent_accepted_at": timezone.now(),
            },
        )
        if not created and not user.consent_accepted:
            user.consent_accepted = True
            user.consent_accepted_at = timezone.now()
            user.save(update_fields=["consent_accepted", "consent_accepted_at"])

        login(request, user)
        request.session.pop("dev_test_otp", None)
        messages.success(request, "Logged in successfully!")
        return redirect("clinics:book_token")

    return render(
        request,
        "accounts/verify_otp.html",
        {"phone": phone, "dev_test_otp": dev_test_otp},
    )


def staff_login_view(request):
    clinic = Clinic.objects.filter(is_active=True).first()
    raw_username = ""

    if request.method == "POST":
        raw_username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")

        # Case-insensitive username lookup; password remains strictly case-sensitive
        matched_user = User.objects.filter(username__iexact=raw_username).first()
        user = (
            authenticate(request, username=matched_user.username, password=password)
            if matched_user
            else None
        )

        if user is not None and (
            user.role in (User.ROLE_RECEPTIONIST, User.ROLE_DOCTOR, User.ROLE_ADMIN)
            or user.is_superuser
        ):
            login(request, user)
            messages.success(request, f"Welcome back, {user.username}!")
            if user.role == User.ROLE_DOCTOR:
                return redirect("clinics:doctor_queue")
            if user.role == User.ROLE_RECEPTIONIST:
                return redirect("clinics:reception_queue")
            return redirect("clinics:reception_queue")

        messages.error(request, "Invalid staff username or password.")

    return render(
        request,
        "accounts/staff_login.html",
        {"clinic": clinic, "username": raw_username},
    )


@login_required
def logout_view(request):
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect("home")