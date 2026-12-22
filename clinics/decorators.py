from functools import wraps
from django.contrib import messages
from django.shortcuts import redirect
from accounts.models import User


def staff_required(allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect("accounts:staff_login")
            if request.user.is_superuser or request.user.role in allowed_roles:
                return view_func(request, *args, **kwargs)
            messages.error(request, "You do not have permission to access that page.")
            return redirect("home")
        return _wrapped
    return decorator


receptionist_required = staff_required([User.ROLE_RECEPTIONIST, User.ROLE_ADMIN])
doctor_required = staff_required([User.ROLE_DOCTOR, User.ROLE_ADMIN])