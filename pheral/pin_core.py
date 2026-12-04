"""
Payment PIN: the 6-digit code that guards every action that moves money.
Kept free of imports from api.py so api.py and api_more.py can both use `requires_pin`.
"""
import re
from functools import wraps

from django.contrib.auth.hashers import check_password, make_password
from django.db.models import F
from django.utils import timezone
from rest_framework.response import Response

MAX_TRIES = 5          # wrong tries before a lock
LOCK_MINUTES = 15


def _err(code, message, http=400, **extra):
    return Response({"error": {"code": code, "message": message, **extra}}, status=http)


def pin_problem(pin):
    """Returns a message if the PIN is not allowed, else None."""
    pin = str(pin or "")
    if not re.fullmatch(r"\d{6}", pin):
        return "Your PIN must be exactly 6 digits."
    if len(set(pin)) == 1:
        return "Pick a PIN that isn't the same digit repeated."
    if pin in "0123456789" or pin in "9876543210":
        return "Pick a PIN that isn't a simple sequence like 123456."
    return None


def set_pin(user, pin):
    user.pin_hash = make_password(pin)
    user.pin_failed = 0
    user.pin_locked_until = None
    user.save(update_fields=["pin_hash", "pin_failed", "pin_locked_until"])


def check_pin(user, pin):
    """None when the PIN is right; otherwise an error Response to return straight away."""
    from .models import User
    user.refresh_from_db(fields=["pin_hash", "pin_failed", "pin_locked_until"])
    if not user.pin_hash:
        return _err("pin_not_set", "Create your payment PIN first.", 403)
    now = timezone.now()
    if user.pin_locked_until and user.pin_locked_until > now:
        secs = int((user.pin_locked_until - now).total_seconds())
        mins = max(1, (secs + 59) // 60)
        return _err("pin_locked", f"Too many wrong tries. Try again in {mins} minute{'s' if mins != 1 else ''}.",
                    423, retry_after=secs)
    if check_password(str(pin or ""), user.pin_hash):
        if user.pin_failed or user.pin_locked_until:
            User.objects.filter(pk=user.pk).update(pin_failed=0, pin_locked_until=None)
        return None
    User.objects.filter(pk=user.pk).update(pin_failed=F("pin_failed") + 1)
    user.refresh_from_db(fields=["pin_failed"])
    left = MAX_TRIES - user.pin_failed
    if left <= 0:
        from datetime import timedelta
        User.objects.filter(pk=user.pk).update(pin_failed=0, pin_locked_until=now + timedelta(minutes=LOCK_MINUTES))
        return _err("pin_locked", f"Too many wrong tries. Try again in {LOCK_MINUTES} minutes.", 423,
                    retry_after=LOCK_MINUTES * 60)
    return _err("pin_wrong", f"Wrong PIN. {left} {'try' if left == 1 else 'tries'} left.", 403, tries_left=left)


def requires_pin(method):
    """
    Put ABOVE @idempotent: a wrong PIN must not be cached as the answer for that Idempotency-Key,
    or the user could never retry with the right one.
    """
    @wraps(method)
    def wrapper(self, request, *args, **kwargs):
        bad = check_pin(request.user, request.data.get("pin"))
        if bad is not None:
            return bad
        return method(self, request, *args, **kwargs)
    return wrapper