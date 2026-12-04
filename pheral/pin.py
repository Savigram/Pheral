"""Payment PIN endpoints (mounted at /api/v1/pin/...)."""
from django.urls import path
from django.utils import timezone
from rest_framework.response import Response

from .api import Base, MoneyThrottle, err, invalid
from .pin_core import check_pin, pin_problem, set_pin


class PinStatusView(Base):
    def get(self, request):
        u = request.user
        locked = bool(u.pin_locked_until and u.pin_locked_until > timezone.now())
        return Response({"has_pin": bool(u.pin_hash), "locked": locked})


class PinSetView(Base):
    """First-time PIN. Needs the account password so a stolen, unlocked phone can't create one."""
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        u = request.user
        if u.pin_hash:
            return err("pin_exists", "You already have a PIN. Use change or reset.", 409)
        if not u.check_password(str(request.data.get("password", ""))):
            return invalid({"password": "Wrong password."})
        problem = pin_problem(request.data.get("pin"))
        if problem:
            return invalid({"pin": problem})
        set_pin(u, str(request.data["pin"]))
        return Response({"ok": True}, status=201)


class PinChangeView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        bad = check_pin(request.user, request.data.get("old_pin"))
        if bad is not None:
            return bad
        problem = pin_problem(request.data.get("new_pin"))
        if problem:
            return invalid({"new_pin": problem})
        set_pin(request.user, str(request.data["new_pin"]))
        return Response({"ok": True})


class PinResetView(Base):
    """Forgot PIN: prove it's you with the account password, then choose a new one."""
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        u = request.user
        if not u.check_password(str(request.data.get("password", ""))):
            return invalid({"password": "Wrong password."})
        problem = pin_problem(request.data.get("new_pin"))
        if problem:
            return invalid({"new_pin": problem})
        set_pin(u, str(request.data["new_pin"]))
        return Response({"ok": True})


class PinVerifyView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        bad = check_pin(request.user, request.data.get("pin"))
        return bad if bad is not None else Response({"ok": True})


urlpatterns = [
    path("pin/", PinStatusView.as_view()),
    path("pin/set/", PinSetView.as_view()),
    path("pin/change/", PinChangeView.as_view()),
    path("pin/reset/", PinResetView.as_view()),
    path("pin/verify/", PinVerifyView.as_view()),
]