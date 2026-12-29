"""
Pheral mobile API (Django REST framework). One file, mounted at /api/v1/.

The web app keeps using views.py. This file never re-implements money or chat rules:
it calls the same helpers (send_wallet_payment, initiate_bank_transfer, push_message, ...).
Three small pieces are copied from views.py because they were tied to request/redirect code:
activate_user, _save_message, accept_gig. If you change the web version, change these too.
"""
import hmac
import json
import logging
import re
import uuid
from decimal import Decimal
from datetime import datetime, timedelta, timezone as dt_timezone
from functools import wraps

import requests
from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async
from channels.middleware import BaseMiddleware
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, DateTimeField, Exists, F, IntegerField, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from . import views as core
from .consumers import (LIVE_SMALL_CHAT_LIMIT, broadcast_disappear, broadcast_job_event, broadcast_read, notify_inbox_delivered, notify_user, serialize_job,
                        serialize_message)
from .guards import (blocked_between, blocked_ids, blocked_response, check_daily_limit, check_monthly_bank_limit,
                     check_pocket_room, pocket_summary)
from .pin_core import requires_pin
from .star_core import DISAPPEAR_CHOICES, purge_expired_messages, star_user_ids
from .geo import CITY_SUGGESTIONS, STATE_CHOICES, guess_state, normalize_state, state_label
from .models import (
    BankAccount, Block, Contact, Conversation, ConversationParticipant, Currency, HireJob, HireRequest, Message,
    MessageRead, NetworkProvider, Notification, PheralTransaction, PhoneOTP, Post, PostComment, PostLike, PushDevice, User,
    Wallet, send_mobile_push, send_mobile_push_many,
)

logger = logging.getLogger("pheral")


# ============================================================
# BASE CLASSES / HELPERS
# ============================================================

def err(code, message, http=400, **extra):
    return Response({"error": {"code": code, "message": message, **extra}}, status=http)


def invalid(fields):
    """fields: {"phone_number": "Incorrect number...", ...}"""
    return err("validation", "Please check the highlighted fields.", 400, fields=fields)


def qint(request, name, default=None):
    """Integer query parameter, or `default` when missing or not a number (never a 500)."""
    try:
        return int(request.query_params.get(name))
    except (TypeError, ValueError):
        return default


class AuthThrottle(AnonRateThrottle):
    scope = "auth"


class MoneyThrottle(UserRateThrottle):
    scope = "money"


class Base(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [UserRateThrottle]


class Public(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [AuthThrottle]


def idempotent(method):
    """
    Phones drop connections and apps retry. The app sends one fresh UUID per user action in an
    `Idempotency-Key` header and reuses it on retries, so a retry replays the first answer
    instead of moving money twice.
    """
    @wraps(method)
    def wrapper(self, request, *args, **kwargs):
        key = (request.headers.get("Idempotency-Key") or "")[:64]
        if not key:
            return err("idempotency_key_required", "Send an Idempotency-Key header.")
        ck = f"idem:{request.user.pk}:{request.path}:{key}"
        hit = cache.get(ck)
        if hit:
            return Response(hit["data"], status=hit["status"])
        if not cache.add(ck + ":lock", 1, 30):
            return err("in_progress", "That request is still being processed.", 409)
        try:
            response = method(self, request, *args, **kwargs)
        finally:
            cache.delete(ck + ":lock")
        if response.status_code < 500:
            cache.set(ck, {"data": response.data, "status": response.status_code}, 86400)
        return response
    return wrapper


def tokens_for(user):
    refresh = RefreshToken.for_user(user)
    return {"access": str(refresh.access_token), "refresh": str(refresh)}


def avatar_of(user):
    try:
        return user.avatar.url if user.avatar else None
    except Exception:
        return None


def user_brief(user):
    return {"id": user.pk, "username": user.username, "name": user.display_name, "avatar": avatar_of(user),
            "star": user.pk in star_user_ids()}


def user_full(user):
    return {**user_brief(user), "first_name": user.first_name, "last_name": user.last_name, "bio": user.bio,
            "phone_number": user.phone_number, "has_pin": bool(user.pin_hash), "home_state": user.home_state, "home_city": user.home_city}


def activate_user(user):
    """Copy of the body of views._finish_signup, minus the session login."""
    user.is_phone_verified = True
    user.save(update_fields=["is_phone_verified"])
    core.get_or_create_wallet_token(user)
    currency = core.get_default_currency(user)
    if currency:
        core.get_or_create_wallet(user, currency)


def check_region_phone(region, phone):
    region = (region or core.DEFAULT_REGION).strip().upper()
    if region not in dict(core.SUPPORTED_REGIONS):
        return None, {"region": "We don't support that country yet."}
    e164, reason, _ = core.validate_phone(phone or "", region)
    if reason:
        message = "That number doesn't match the country you selected." if reason == "wrong_country" else "Incorrect number for the selected country."
        hint = core.phone_format_hint(region)
        return None, {"phone_number": f"{message} {hint}".strip()}
    return e164, None


# ============================================================
# AUTH
# ============================================================

class RegisterView(Public):
    def post(self, request):
        d = request.data
        username = str(d.get("username", "")).strip()
        first, last = str(d.get("first_name", "")).strip(), str(d.get("last_name", "")).strip()
        password = str(d.get("password", ""))
        problems = {}

        if not core.USERNAME_RE.fullmatch(username):
            problems["username"] = "3-30 characters: letters, numbers, underscores or dots."
        if not first:
            problems["first_name"] = "Required."
        if not last:
            problems["last_name"] = "Required."
        if d.get("terms_accepted") not in (True, "true", "True", "on", 1, "1"):
            problems["terms_accepted"] = "You must accept the Terms of Service."

        phone, phone_problem = check_region_phone(d.get("region"), str(d.get("phone_number", "")).strip())
        problems.update(phone_problem or {})

        try:
            validate_password(password)
        except DjangoValidationError as exc:
            problems["password"] = " ".join(exc.messages)

        if "username" not in problems and User.objects.filter(username__iexact=username).exists():
            problems["username"] = "That username is already taken."
        if phone and User.objects.filter(phone_number=phone).exists():
            problems["phone_number"] = "That phone number is already registered."
        if problems:
            return invalid(problems)

        user = User.objects.create_user(
            username=username, phone_number=phone, password=password,
            first_name=first, last_name=last, is_phone_verified=False,
        )
        core.issue_phone_otp(user)
        return Response({"phone_number": phone, "next": "verify"}, status=201)


class VerifyView(Public):
    def post(self, request):
        phone, problem = check_region_phone(request.data.get("region"), str(request.data.get("phone_number", "")).strip())
        if problem:
            return invalid(problem)
        user = User.objects.filter(phone_number=phone).first()
        if not user:
            return err("invalid_code", "Invalid or expired code.")
        code = str(request.data.get("code", "")).strip()
        # TESTING ONLY: a fixed code for SIGN-UP verification (never for password reset). It only works when
        # MASTER_OTP_CODE and ALLOW_MASTER_OTP=true are both set in the environment. Remove both for launch.
        master = getattr(settings, "MASTER_OTP_CODE", "")
        if master and hmac.compare_digest(code, str(master)):
            logger.warning("MASTER OTP used for sign-up verification (user=%s)", user.pk)
            ok, message = True, None
        else:
            ok, message = core.check_phone_otp(user, code, PhoneOTP.PURPOSE_VERIFICATION)
        if not ok:
            return err("invalid_code", message)
        activate_user(user)
        return Response({**tokens_for(user), "user": user_full(user)})


class UsernameCheckView(Public):
    """Live "is this username free?" check for the sign-up screen."""
    throttle_classes = []

    def get(self, request):
        u = str(request.query_params.get("u", "")).strip().lstrip("@")
        if not core.USERNAME_RE.fullmatch(u):
            return Response({"available": False, "reason": "3-30 characters: letters, numbers, underscores or dots."})
        taken = User.objects.filter(username__iexact=u).exists()
        return Response({"available": not taken, "reason": "That username is taken." if taken else ""})


class ResendView(Public):
    def post(self, request):
        phone, problem = check_region_phone(request.data.get("region"), str(request.data.get("phone_number", "")).strip())
        if problem:
            return invalid(problem)
        user = User.objects.filter(phone_number=phone, is_phone_verified=False).first()
        # Same answer either way, so this can't be used to find registered numbers.
        if user and core.otp_resend_allowed(user, PhoneOTP.PURPOSE_VERIFICATION):
            core.issue_phone_otp(user)
        return Response({"sent": True})


class ForgotView(Public):
    """Step 1 of "forgot password": text a code to the phone. Same answer whether or not the number exists."""
    def post(self, request):
        phone, problem = check_region_phone(request.data.get("region"), str(request.data.get("phone_number", "")).strip())
        if problem:
            return invalid(problem)
        user = User.objects.filter(phone_number=phone, is_active=True, is_phone_verified=True).first()
        if user and core.otp_resend_allowed(user, PhoneOTP.PURPOSE_PASSWORD_RESET):
            core.issue_phone_otp(user, PhoneOTP.PURPOSE_PASSWORD_RESET)
        return Response({"sent": True})


class ResetView(Public):
    """Step 2: the code plus a new password. The user then logs in normally."""
    def post(self, request):
        phone, problem = check_region_phone(request.data.get("region"), str(request.data.get("phone_number", "")).strip())
        if problem:
            return invalid(problem)
        user = User.objects.filter(phone_number=phone, is_active=True, is_phone_verified=True).first()
        if not user:
            return err("invalid_code", "Invalid or expired code.")
        new_password = str(request.data.get("new_password", ""))
        try:
            validate_password(new_password, user)       # checked first so a weak password doesn't burn the code
        except DjangoValidationError as exc:
            return invalid({"new_password": " ".join(exc.messages)})
        ok, message = core.check_phone_otp(user, str(request.data.get("code", "")).strip(), PhoneOTP.PURPOSE_PASSWORD_RESET)
        if not ok:
            return err("invalid_code", message)
        user.set_password(new_password)
        user.save(update_fields=["password"])
        try:                                            # sign out every other device
            from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
            for t in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=t)
        except Exception:
            logger.warning("Could not blacklist old tokens after a password reset", exc_info=True)
        return Response({"ok": True})


class ChangePasswordView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        if not request.user.check_password(str(request.data.get("old_password", ""))):
            return invalid({"old_password": "Wrong password."})
        new_password = str(request.data.get("new_password", ""))
        try:
            validate_password(new_password, request.user)
        except DjangoValidationError as exc:
            return invalid({"new_password": " ".join(exc.messages)})
        request.user.set_password(new_password)
        request.user.save(update_fields=["password"])
        return Response({"ok": True})


class LoginView(Public):
    def post(self, request):
        phone, problem = check_region_phone(request.data.get("region"), str(request.data.get("phone_number", "")).strip())
        if problem:
            return invalid(problem)
        user = authenticate(request, phone_number=phone, password=str(request.data.get("password", "")))
        if user is None or not user.is_active:
            return err("invalid_credentials", "Invalid phone number or password.", 401)
        if not user.is_phone_verified:
            if core.otp_resend_allowed(user, PhoneOTP.PURPOSE_VERIFICATION):
                core.issue_phone_otp(user)
            return err("phone_unverified", "Verify your phone number to continue.", 403)
        user.last_seen = timezone.now()
        user.save(update_fields=["last_seen"])
        return Response({**tokens_for(user), "user": user_full(user)})


class LogoutView(Base):
    def post(self, request):
        try:
            RefreshToken(str(request.data.get("refresh", ""))).blacklist()
        except Exception:
            pass
        token = str(request.data.get("push_token", "")).strip()
        if token:
            PushDevice.objects.filter(user=request.user, token=token).update(is_active=False)
        return Response(status=204)


# ============================================================
# ME / PROFILE / LOCATION / COUNTS
# ============================================================

class MeView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        return Response(user_full(request.user))

    def patch(self, request):
        user, d = request.user, request.data
        fields = []
        for name in ("first_name", "last_name"):
            if name in d:
                value = str(d[name]).strip()
                if not value:
                    return invalid({name: "Required."})
                setattr(user, name, value[:100])
                fields.append(name)
        if "bio" in d:
            user.bio = str(d["bio"]).strip()[:500]
            fields.append("bio")
        if request.FILES.get("avatar"):
            user.avatar = request.FILES["avatar"]
            fields.append("avatar")
        if fields:
            user.save(update_fields=fields)
        return Response(user_full(user))

    def delete(self, request):
        """In-app account deletion (required by the App Store). Refuses while money is in the wallet."""
        if Wallet.objects.filter(user=request.user, balance__gt=0).exists():
            return err("balance_remaining", "Withdraw or spend your wallet balance before deleting your account.", 409)
        request.user.is_active = False
        request.user.save(update_fields=["is_active"])
        PushDevice.objects.filter(user=request.user).update(is_active=False)
        return Response(status=204)


class LocationView(Base):
    """Sets home state/city (ranks the gig feed). Send city, state or both."""
    def get(self, request):
        return Response({"states": [{"value": v, "label": l} for v, l in STATE_CHOICES], "cities": CITY_SUGGESTIONS,
                         "state": request.user.home_state, "city": request.user.home_city})

    def put(self, request):
        city = str(request.data.get("city", "")).strip()[:60].title()
        raw_state = str(request.data.get("state", "")).strip()
        state = normalize_state(raw_state) if raw_state else guess_state(city)
        if not state:
            return invalid({"state": "Choose a state from the list."})
        request.user.home_state, request.user.home_city = state, city
        request.user.save(update_fields=["home_state", "home_city"])
        return Response({"state": state, "label": state_label(state), "city": city})


class CountsView(Base):
    def get(self, request):
        u = request.user
        unread_chats = (
            Message.objects.filter(
                conversation__participants__user=u, conversation__is_active=True,
                conversation__participants__is_archived=False, conversation__participants__is_muted=False,
                is_deleted=False,
            ).filter(
                Q(conversation__participants__last_read_at__isnull=True)
                | Q(created_at__gt=F("conversation__participants__last_read_at"))
            ).exclude(sender=u).exclude(message_type="system").values("conversation_id").distinct().count()
        )
        return Response({"unread_chats": unread_chats,
                         "unread_notifications": Notification.objects.filter(user=u, is_read=False).count()})


# ============================================================
# CHAT
# ============================================================

EPOCH = Value(datetime(1970, 1, 1, tzinfo=dt_timezone.utc), output_field=DateTimeField())


def message_json(message, user):
    data = serialize_message(message)
    data.setdefault("created_iso", message.created_at.isoformat())
    data["mine"] = message.sender_id == user.pk
    return data


def _tick_state(m, peers, u):
    """Delivered / read flags for the chat list, for my own last message (small chats only)."""
    if m.sender_id != u.pk:
        return {}
    others = [x for x in peers if x.user_id != u.pk]
    if not others or len(others) > LIVE_SMALL_CHAT_LIMIT:
        return {"delivered": False, "read": False}
    read = all(x.last_read_at and x.last_read_at >= m.created_at for x in others)
    delivered = read or all(x.last_delivered_at and x.last_delivered_at >= m.created_at for x in others)
    return {"delivered": delivered, "read": read}


class ConversationsView(Base):
    def get(self, request):
        u = request.user
        purge_expired_messages()
        stars = star_user_ids()
        newest = (Message.objects.filter(conversation=OuterRef("conversation_id"), is_deleted=False,
                                         created_at__gt=Coalesce(OuterRef("cleared_at"), EPOCH))
                  .order_by("-created_at"))
        unread = (
            Message.objects.filter(conversation=OuterRef("conversation_id"), is_deleted=False, created_at__gt=OuterRef("lr"))
            .exclude(sender=u).exclude(message_type="system")
            .values("conversation").annotate(c=Count("pk")).values("c")[:1]
        )
        parts = list(
            ConversationParticipant.objects.filter(user=u, conversation__is_active=True)
            .select_related("conversation")
            .prefetch_related(Prefetch("conversation__participants",
                                       queryset=ConversationParticipant.objects.select_related("user"), to_attr="peers"))
            .annotate(
                lr=Coalesce("last_read_at", EPOCH),
                last_id=Subquery(newest.values("id")[:1]),
                unread=Coalesce(Subquery(unread, output_field=IntegerField()), Value(0)),
            )
        )
        last = Message.objects.select_related("sender").in_bulk([p.last_id for p in parts if p.last_id])

        rows = []
        for p in parts:
            c = p.conversation
            group = c.conversation_type == Conversation.ConversationType.GROUP
            other = None if group else next((x.user for x in c.peers if x.user_id != u.pk), None)
            m = last.get(p.last_id)
            try:
                group_avatar = c.avatar.url if c.avatar else None
            except Exception:
                group_avatar = None
            rows.append({
                "id": c.pk, "is_group": group,
                "title": (c.name or "Group") if group else (other.display_name if other else "Unknown user"),
                "avatar": group_avatar if group else (avatar_of(other) if other else None),
                "other_user_id": other.pk if other else None,
                "other_username": other.username if other else None,
                "other_star": bool(other and other.pk in stars),
                "disappear_seconds": c.disappear_seconds,
                "last_message": ({"type": m.message_type, "content": m.content, "mine": m.sender_id == u.pk,
                                  "sender": ((m.sender.first_name or m.sender.username) if m.sender else ""),
                                  "at": m.created_at.isoformat(), **_tick_state(m, c.peers, u)} if m else None),
                "unread": p.unread, "pinned": p.is_pinned, "muted": p.is_muted, "archived": p.is_archived,
                "sort_at": (m.created_at if m else c.created_at),
            })
        rows.sort(key=lambda r: r["sort_at"], reverse=True)
        rows.sort(key=lambda r: not r["pinned"])        # stable: pinned first, newest within each
        for r in rows:
            r["sort_at"] = r["sort_at"].isoformat()
        return Response({"results": rows})


class ConversationDetailView(Base):
    def patch(self, request, pk):
        part = get_object_or_404(ConversationParticipant, conversation_id=pk, user=request.user)
        changed = []
        for key, field in (("pinned", "is_pinned"), ("muted", "is_muted"), ("archived", "is_archived")):
            if key in request.data:
                setattr(part, field, request.data[key] in (True, "true", "True", 1, "1"))
                changed.append(field)
        if changed:
            part.save(update_fields=changed)
        conv = part.conversation
        if "disappear_seconds" in request.data:
            try:
                seconds = int(request.data["disappear_seconds"])
            except (TypeError, ValueError):
                return err("invalid", "Choose a valid timer.")
            if seconds not in DISAPPEAR_CHOICES:
                return err("invalid", "Choose off, 24 hours, 7 days or 90 days.")
            if conv.conversation_type == Conversation.ConversationType.GROUP and not part.is_admin:
                return err("admins_only", "Only group admins can change this.", 403)
            if seconds != conv.disappear_seconds:
                conv.disappear_seconds = seconds
                conv.save(update_fields=["disappear_seconds", "updated_at"])
                label = {86400: "24 hours", 7 * 86400: "7 days", 90 * 86400: "90 days"}.get(seconds)
                who = request.user.first_name or request.user.username
                note = Message.objects.create(
                    conversation=conv, sender=request.user, message_type="system",
                    content=(f"{who} turned on disappearing messages: {label}" if seconds
                             else f"{who} turned off disappearing messages"))
                core.push_message(note)
                transaction.on_commit(lambda: broadcast_disappear(conv.pk, seconds, request.user.pk))
        return Response({"pinned": part.is_pinned, "muted": part.is_muted, "archived": part.is_archived,
                         "disappear_seconds": conv.disappear_seconds})


class StartChatView(Base):
    def post(self, request):
        other = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        if not other:
            return err("not_found", "No such user.", 404)
        if other.pk == request.user.pk:
            return err("self", "You can't chat with yourself.")
        if blocked_between(request.user, other):
            return blocked_response()
        return Response({"conversation_id": core.get_or_create_direct_conversation(request.user, other).pk})


def _save_message(user, conversation, participant, content, attachment, voice_note, reply_to_id, client_id=""):
    """Copy of views._save_posted_message with the request replaced by plain arguments."""
    reply_to = None
    if reply_to_id:
        reply_to = Message.objects.filter(pk=reply_to_id, conversation=conversation, is_deleted=False).first()

    message_type, uploaded = Message.MessageType.TEXT, None
    if voice_note:
        uploaded, message_type = voice_note, Message.MessageType.VOICE
    elif attachment:
        uploaded = attachment
        ctype = (getattr(attachment, "content_type", "") or "").lower()
        if ctype.startswith("image/"):
            message_type = Message.MessageType.IMAGE
        elif ctype.startswith("video/"):
            message_type = Message.MessageType.VIDEO
        else:
            message_type = Message.MessageType.FILE

    if not (content or uploaded):
        return None

    if client_id:                                   # a retry of a send that already went through
        already = Message.objects.filter(sender=user, client_id=client_id).first()
        if already:
            return already

    try:
        message = Message.objects.create(conversation=conversation, sender=user, message_type=message_type,
                                         content=content, attachment=uploaded, reply_to=reply_to, client_id=client_id)
    except IntegrityError:                          # two retries raced; the other one won
        return Message.objects.filter(sender=user, client_id=client_id).first()
    now = timezone.now()
    conversation.updated_at = now
    conversation.save(update_fields=["updated_at"])
    participant.last_read_at = now
    participant.save(update_fields=["last_read_at"])
    core.push_message(message)
    return message


def send_text_live(user, conversation_id, content, reply_to_id, client_id):
    """
    A text message sent over the app's live connection. Same rules as MessagesView.post (member of the
    chat, not blocked, admins-only groups), same saving and broadcasting (_save_message).
    Returns (message_json, None) or (None, (code, text)). Sync: call it from a thread.
    """
    conv = Conversation.objects.filter(pk=conversation_id, is_active=True, participants__user=user).first()
    if conv is None:
        return None, ("not_found", "We couldn't find that chat.")
    part = ConversationParticipant.objects.filter(conversation=conv, user=user).first()
    if part is None:
        return None, ("not_found", "We couldn't find that chat.")
    peer = direct_peer(conv, user)
    if peer is not None and blocked_between(user, peer):
        return None, ("blocked", "You can't do that with this person.")
    if conv.only_admins_post and not part.is_admin:
        return None, ("admins_only", "Only admins can send messages in this group.")
    content = str(content or "").strip()
    if not content:
        return None, ("empty", "Nothing to send.")
    if len(content) > 8000:
        return None, ("too_long", "That message is too long.")
    message = _save_message(user, conv, part, content, None, None, reply_to_id or None,
                            str(client_id or "").strip()[:64])
    if message is None:
        return None, ("empty", "Nothing to send.")
    return message_json(message, user), None


class MessagesView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _conv(self, request, pk):
        conv = get_object_or_404(Conversation, pk=pk, is_active=True, participants__user=request.user)
        part = get_object_or_404(ConversationParticipant, conversation=conv, user=request.user)
        return conv, part

    def get(self, request, pk):
        conv, part = self._conv(request, pk)
        purge_expired_messages()
        limit = min(qint(request, "limit") or 40, 100)
        qs = (Message.objects.filter(conversation=conv)
              .select_related("sender", "reply_to", "reply_to__sender", "receipt", "transaction", "transaction__currency", "status_link")
              .prefetch_related("reactions"))
        if part.cleared_at:
            qs = qs.filter(created_at__gt=part.cleared_at)
        q = request.query_params.get("q", "").strip()
        if q:                                                       # search in this chat
            qs = qs.filter(content__icontains=q, is_deleted=False).exclude(message_type="system")
        if request.query_params.get("before"):
            qs = qs.filter(pk__lt=(qint(request, "before") or 0))
        if request.query_params.get("after"):                       # catch-up after a dropped socket
            qs = qs.filter(pk__gt=qint(request, "after") or 0)
            page = list(qs.order_by("pk")[:limit])
        else:
            page = list(qs.order_by("-pk")[:limit])[::-1]
        read_by_others = set(
            MessageRead.objects.filter(message__in=[m.pk for m in page], message__sender=request.user)
            .exclude(user=request.user).values_list("message_id", flat=True)
        )
        others = list(ConversationParticipant.objects.filter(conversation=conv).exclude(user=request.user)
                      .values_list("last_delivered_at", "last_read_at")[:LIVE_SMALL_CHAT_LIMIT + 1])
        if len(others) > LIVE_SMALL_CHAT_LIMIT:
            others = []                                             # big groups stay quiet
        results = []
        for m in page:
            if m.is_deleted:        # a tombstone, so the other phone can remove it too
                results.append({"id": m.pk, "message_type": "deleted", "content": "", "client_id": m.client_id or "",
                                "created_iso": m.created_at.isoformat(), "mine": m.sender_id == request.user.pk,
                                "sender_first_name": m.sender.first_name if m.sender else "", "read": False})
                continue
            item = message_json(m, request.user)
            item["read"] = m.pk in read_by_others
            item["delivered"] = bool(others) and all(
                (d and d >= m.created_at) or (r and r >= m.created_at) for d, r in others)
            results.append(item)
        return Response({"results": results, "has_more": len(page) == limit})

    def post(self, request, pk):
        conv, part = self._conv(request, pk)
        peer = direct_peer(conv, request.user)
        if peer is not None and blocked_between(request.user, peer):
            return blocked_response()
        if conv.only_admins_post and not part.is_admin:
            return err("admins_only", "Only admins can send messages in this group.", 403)
        files = request.FILES
        if any(f.size > 25 * 1024 * 1024 for f in files.values()):
            return err("file_too_large", "Files can be 25 MB at most.", 413)
        message = _save_message(
            request.user, conv, part, str(request.data.get("content", "")).strip(),
            files.get("attachment"), files.get("voice_note"), request.data.get("reply_to") or None,
            str(request.data.get("client_id", "")).strip()[:64],
        )
        if message is None:
            return err("empty", "Nothing to send.")
        return Response(message_json(message, request.user), status=201)


def direct_peer(conv, user):
    """The other person in a direct chat, or None for a group."""
    if conv.conversation_type != Conversation.ConversationType.DIRECT:
        return None
    other = ConversationParticipant.objects.filter(conversation=conv).exclude(user=user).select_related("user").first()
    return other.user if other else None


class ConversationMediaView(Base):
    """Photos, videos and documents shared in a chat (the "Media" screen). ?kind=image|video|file, default photos and videos."""
    def get(self, request, pk):
        conv = get_object_or_404(Conversation, pk=pk, is_active=True, participants__user=request.user)
        part = get_object_or_404(ConversationParticipant, conversation=conv, user=request.user)
        kinds = [request.query_params["kind"]] if request.query_params.get("kind") in ("image", "video", "file", "voice") else ["image", "video"]
        qs = Message.objects.filter(conversation=conv, is_deleted=False, message_type__in=kinds).order_by("-pk")
        if part.cleared_at:
            qs = qs.filter(created_at__gt=part.cleared_at)
        if request.query_params.get("before"):
            qs = qs.filter(pk__lt=(qint(request, "before") or 0))
        page = list(qs[:40])
        out = []
        for m in page:
            try:
                url = m.attachment.url if m.attachment else ""
            except Exception:
                url = ""
            out.append({"id": m.pk, "type": m.message_type, "url": url, "created_iso": m.created_at.isoformat(),
                        "mine": m.sender_id == request.user.pk})
        return Response({"results": out, "next_before": page[-1].pk if len(page) == 40 else None})


class ConversationClearView(Base):
    """"Clear chat": hides everything so far for YOU only. The other person keeps their copy."""
    def post(self, request, pk):
        part = get_object_or_404(ConversationParticipant, conversation_id=pk, user=request.user)
        part.cleared_at = timezone.now()
        part.save(update_fields=["cleared_at"])
        return Response(status=204)


class MessageDetailView(Base):
    def delete(self, request, pk):
        m = get_object_or_404(Message, pk=pk, sender=request.user)
        if m.message_type not in ("text", "image", "voice", "video", "file"):
            return err("invalid", "This message can't be deleted.")
        m.is_deleted = True
        m.content = ""
        m.save(update_fields=["is_deleted", "content"])
        return Response(status=204)


    def patch(self, request, pk):
        """Edit your own text message for a short time after sending. Everyone's phone updates live."""
        m = get_object_or_404(Message.objects.select_related("conversation"), pk=pk, sender=request.user)
        if m.is_deleted or m.message_type != "text":
            return err("invalid", "This message can't be edited.")
        window = int(getattr(settings, "MESSAGE_EDIT_MINUTES", 15))
        if timezone.now() - m.created_at > timedelta(minutes=window):
            return err("too_late", f"Messages can only be edited for {window} minutes after sending.")
        if m.expires_at and m.expires_at <= timezone.now():
            return err("invalid", "This message can't be edited.")
        peer = direct_peer(m.conversation, request.user)
        if peer is not None and blocked_between(request.user, peer):
            return blocked_response()
        content = str(request.data.get("content", "")).strip()
        if not content:
            return err("empty", "A message can't be empty.")
        if len(content) > 4000:
            return err("invalid", "That message is too long.")
        if content == m.content:
            return Response(message_json(m, request.user))
        m.content = content
        m.edited_at = timezone.now()
        m.save(update_fields=["content", "edited_at"])
        core.push_message(m)        # same live path as a new message; phones replace the old text
        return Response(message_json(m, request.user))


class DeliveredView(Base):
    """The phone says: I have received everything addressed to me so far (grey double tick for the senders)."""
    def post(self, request):
        u = request.user
        newer = (Message.objects.filter(conversation=OuterRef("conversation_id"),
                                        created_at__gt=Coalesce(OuterRef("last_delivered_at"), EPOCH))
                 .exclude(sender=OuterRef("user")).exclude(message_type="system"))
        changed = list(ConversationParticipant.objects.filter(user=u, conversation__is_active=True)
                       .filter(Exists(newer)).values_list("conversation_id", flat=True))
        if changed:
            ConversationParticipant.objects.filter(user=u, conversation_id__in=changed).update(last_delivered_at=timezone.now())
            for cid in changed:
                notify_inbox_delivered(cid, u.pk)
        return Response(status=204)


class ReadView(Base):
    def post(self, request, pk):
        conv = get_object_or_404(Conversation, pk=pk, participants__user=request.user)
        try:
            up_to = int(request.data.get("up_to") or 0)
        except (TypeError, ValueError):
            return err("invalid", "up_to must be a message id.")
        ids = list(
            Message.objects.filter(conversation=conv, pk__lte=up_to, is_deleted=False)
            .exclude(sender=request.user).exclude(message_type="system")
            .exclude(read_receipts__user=request.user).values_list("pk", flat=True)
        )
        if ids:
            MessageRead.objects.bulk_create([MessageRead(message_id=i, user=request.user) for i in ids], ignore_conflicts=True)
            broadcast_read(conv.pk, request.user.pk, max(ids))
        ConversationParticipant.objects.filter(conversation=conv, user=request.user).update(last_read_at=timezone.now())
        return Response(status=204)


# ============================================================
# PEOPLE
# ============================================================

class UserSearchView(Base):
    def get(self, request):
        q = request.query_params.get("q", "").strip()
        if len(q) < 2:
            return Response({"results": []})
        users = (User.objects.filter(is_active=True)
                 .filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
                 .exclude(pk=request.user.pk).exclude(pk__in=blocked_ids(request.user)).order_by("username")[:20])
        return Response({"results": [user_brief(u) for u in users]})


class UserProfileView(Base):
    """Another person's profile. Their phone number is only shown once you have saved each other."""
    def get(self, request, username):
        u = User.objects.filter(username__iexact=username.lstrip("@"), is_active=True).first()
        if not u or u.pk in blocked_ids(request.user):
            return err("not_found", "We couldn't find that person.", 404)
        saved_by_me = Contact.objects.filter(owner=request.user, contact_user=u).exists()
        saved_me = Contact.objects.filter(owner=u, contact_user=request.user).exists()
        mutual = saved_by_me and saved_me
        return Response({**user_brief(u), "bio": u.bio, "is_contact": saved_by_me, "is_friend": mutual,
                         "phone_number": u.phone_number if (mutual or u.pk == request.user.pk) else "",
                         "blocked": Block.objects.filter(blocker=request.user, blocked=u).exists()})


class ContactsView(Base):
    def get(self, request):
        rows = Contact.objects.filter(owner=request.user).select_related("contact_user").order_by("contact_user__username")
        return Response({"results": [{**user_brief(c.contact_user), "nickname": c.nickname} for c in rows]})

    def post(self, request):
        target = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        if not target or target.pk == request.user.pk:
            return err("invalid", "That user can't be added.")
        nick = str(request.data.get("nickname", "")).strip()[:100]
        contact, created = Contact.objects.get_or_create(owner=request.user, contact_user=target,
                                                         defaults={"phone_number": target.phone_number or "", "nickname": nick})
        if not created and nick and contact.nickname != nick:
            contact.nickname = nick
            contact.save(update_fields=["nickname"])
        return Response({**user_brief(target), "nickname": contact.nickname}, status=201)


class ContactDetailView(Base):
    def delete(self, request, username):
        Contact.objects.filter(owner=request.user, contact_user__username__iexact=username.lstrip("@")).delete()
        return Response(status=204)


class BlocksView(Base):
    """Block someone: no messages, payments, requests or statuses either way. They are not told."""
    def get(self, request):
        rows = Block.objects.filter(blocker=request.user).select_related("blocked").order_by("-pk")
        return Response({"results": [user_brief(b.blocked) for b in rows]})

    def post(self, request):
        target = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        if not target or target.pk == request.user.pk:
            return err("invalid", "That user can't be blocked.")
        Block.objects.get_or_create(blocker=request.user, blocked=target)
        return Response(user_brief(target), status=201)


class BlockDetailView(Base):
    def delete(self, request, username):
        Block.objects.filter(blocker=request.user, blocked__username__iexact=username.lstrip("@")).delete()
        return Response(status=204)


# ============================================================
# WALLET / MONEY
# ============================================================

def _who(u):
    if not u:
        return "", ""
    return (getattr(u, "display_name", "") or u.username), u.username


def txn_json(t, user, detail=False):
    meta = t.metadata or {}
    if t.transaction_type == PheralTransaction.TransactionType.FX:
        direction = "swap"
    elif t.transaction_type == PheralTransaction.TransactionType.TOP_UP:
        direction = "in"
    else:
        direction = "in" if (t.recipient_id == user.pk and t.sender_id != user.pk) else "out"
    data = {
        "reference": t.reference, "type": t.transaction_type, "status": t.status, "direction": direction,
        "amount": str(t.amount), "fee": str(t.fee), "currency": t.currency.code, "symbol": t.currency.symbol,
        "description": t.description, "bank_name": meta.get("bank_name"), "account_last4": meta.get("account_last4"),
        "created_at": t.created_at.isoformat(),
    }
    other = t.recipient if direction == "out" else t.sender
    if direction != "swap" and other is not None and other.pk != user.pk:
        data["person"] = {"name": _who(other)[0], "username": other.username, "avatar": avatar_of(other)}
    if not detail:
        return data
    s_name, s_user = _who(t.sender)
    r_name, r_user = _who(t.recipient)
    paid = t.amount + (t.fee if direction == "out" else 0)
    balance_after = None
    wallet_ids = [w for w in (t.sender_wallet_id if direction != "in" else t.recipient_wallet_id,) if w]
    entry = t.ledger_entries.filter(wallet_id__in=wallet_ids).order_by("pk").last() if wallet_ids else None
    if entry:
        balance_after = str(entry.balance_after)
    data.update({
        "total": str(paid),
        "sender_name": s_name, "sender_username": s_user,
        "recipient_name": r_name, "recipient_username": r_user,
        "account_name": meta.get("account_name"),
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "balance_after": balance_after,
        "session_id": t.external_reference or "",
        "target_currency": meta.get("target_currency"),
        "converted_amount": meta.get("converted_amount"),
        "type_label": t.get_transaction_type_display(),
        "abroad": meta.get("abroad"),
    })
    return data


class WalletsView(Base):
    def get(self, request):
        # One wallet per person: the currency of their own country. Send abroad converts on the way
        # out, so nobody needs (or sees) another country's currency. An old foreign wallet that still
        # holds money stays visible so that balance is never hidden.
        home = core.get_default_currency(request.user)
        if home:
            core.get_or_create_wallet(request.user, home)
        rows = (Wallet.objects.filter(user=request.user, is_active=True).select_related("currency")
                .filter(Q(currency=home) | ~Q(balance=0)).order_by("currency__code"))
        return Response({"results": [{"currency": w.currency.code, "symbol": w.currency.symbol, "name": w.currency.name,
                                      "balance": str(w.balance)} for w in rows]})


class CurrenciesView(Base):
    def get(self, request):
        rows = Currency.objects.filter(is_active=True).order_by("code")
        return Response({"results": [{"code": c.code, "name": c.name, "symbol": c.symbol} for c in rows]})


class TransactionsView(Base):
    def get(self, request):
        qs = (PheralTransaction.objects.filter(Q(sender=request.user) | Q(recipient=request.user))
              .select_related("currency", "sender", "recipient").order_by("-pk"))
        if request.query_params.get("before"):
            qs = qs.filter(pk__lt=(qint(request, "before") or 0))
        if request.query_params.get("type"):
            qs = qs.filter(transaction_type=request.query_params["type"])
        if request.query_params.get("currency"):
            qs = qs.filter(currency__code__iexact=request.query_params["currency"])
        page = list(qs[:30])
        return Response({"results": [txn_json(t, request.user) for t in page],
                         "next_before": page[-1].pk if len(page) == 30 else None})


class TransactionDetailView(Base):
    def get(self, request, reference):
        t = get_object_or_404(PheralTransaction.objects.select_related("currency"),
                              Q(sender=request.user) | Q(recipient=request.user), reference=reference)
        return Response(txn_json(t, request.user, detail=True))


class SendToUserView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request):
        amount = core.parse_amount(request.data.get("amount"))
        recipient = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        currency = Currency.objects.filter(code__iexact=str(request.data.get("currency", "")), is_active=True).first()
        if amount is None or not recipient or not currency:
            return err("invalid", "Check the amount, currency and username.")
        if recipient.pk == request.user.pk:
            return err("self", "You can't send money to yourself.")
        if blocked_between(request.user, recipient):
            return blocked_response()
        their = core.get_default_currency(recipient)
        if their and their.pk != currency.pk:
            return err("currency_mismatch",
                       f"{recipient.display_name} holds {their.code}, so you can't send {currency.code} to them. "
                       "Use Send abroad to pay them in their own currency.")
        over = check_daily_limit(request.user, amount, currency)
        if over:
            return over
        full = check_pocket_room(recipient, amount, currency, who=recipient.display_name)
        if full:
            return full
        try:
            txn, conv = core.send_wallet_payment(request.user, recipient, currency, amount,
                                                 str(request.data.get("description", ""))[:255])
        except core.InsufficientBalance:
            return err("insufficient_balance", "Insufficient Pocket balance.", 402)
        return Response({"reference": txn.reference, "conversation_id": conv.pk, "status": txn.status}, status=201)


class SendAbroadQuoteView(Base):
    """Price a payment to a Pheral user whose wallet currency differs from yours. Nothing moves yet."""
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        recipient = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        amount = core.parse_amount(request.data.get("amount"))
        if not recipient:
            return err("invalid", "We couldn't find that username.")
        if recipient.pk == request.user.pk:
            return err("self", "You can't send money to yourself.")
        if blocked_between(request.user, recipient):
            return blocked_response()
        source = core.get_default_currency(request.user)
        target = core.get_default_currency(recipient)
        if not source or not target:
            return err("unavailable", "Sending abroad isn't available right now.", 503)
        info = {"username": recipient.username, "name": recipient.display_name, "avatar": avatar_of(recipient),
                "from": source.code, "from_symbol": source.symbol, "to": target.code, "to_symbol": target.symbol}
        if source.pk == target.pk:
            return err("same_currency", "They use the same currency as you. Use Send money instead.")
        if amount is None:
            return Response({**info, "quote": None})
        if core.get_or_create_wallet(request.user, source).balance < amount:
            return err("insufficient_balance", "That is more than your available balance.", 402)
        over = check_daily_limit(request.user, amount, source)
        if over:
            return over
        try:
            receive, margin = core.build_fx_quote(request.user, source, target, amount)
        except ValueError as exc:
            if str(exc) == "too_small":
                return err("too_small", "That amount is too small to send.")
            if str(exc) == "stale_rate":
                return err("no_rate", "Rates are being updated. Try again in a few minutes.", 503)
            return err("no_rate", "No exchange rate is available for that pair.")
        token = uuid.uuid4().hex
        ttl = 300
        cache.set(f"abroad_quote:{token}", {
            "user_id": request.user.pk, "recipient_id": recipient.pk, "source_id": source.pk, "target_id": target.pk,
            "amount": str(amount), "receive": str(receive), "margin": str(margin),
        }, ttl)
        pct = core.get_fx_margin_rate() * 100
        fee_source = (amount * pct / 100).quantize(Decimal("1").scaleb(-source.decimal_places))
        return Response({**info, "quote": token, "pay": str(amount), "receive": str(receive),
                         "rate": str(receive / amount), "mid_rate": str((receive + margin) / amount),
                         "fee": str(margin), "fee_source": str(fee_source),
                         "fee_percent": str(pct), "expires_in": ttl})


_REGIONS_BY_CURRENCY = {}


def _regions_by_currency():
    """{currency code: [country codes whose main currency it is]}, built once from Babel."""
    if not _REGIONS_BY_CURRENCY:
        from babel import Locale
        from babel.numbers import get_territory_currencies
        for region in Locale("en").territories:
            if len(region) != 2 or not region.isalpha():
                continue
            try:
                codes = get_territory_currencies(region)
            except Exception:
                continue
            if codes:
                _REGIONS_BY_CURRENCY.setdefault(codes[0], []).append(region)
    return _REGIONS_BY_CURRENCY


def _flag(region):
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in region.upper())


class AbroadCountriesView(Base):
    """Where the caller can send money: every active currency with a usable rate, priced the way a quote is."""

    def get(self, request):
        from babel import Locale
        source = core.get_default_currency(request.user)
        if not source:
            return err("unavailable", "Sending abroad isn't available right now.", 503)
        cache_key = f"abroad_countries:{source.code}"
        cached = cache.get(cache_key)
        if cached:
            return Response(cached)
        core.refresh_rates()
        names = Locale("en").territories
        margin = core.get_fx_margin_rate()
        probe = Decimal("1000000")
        by_currency = _regions_by_currency()
        results = []
        for cur in Currency.objects.filter(is_active=True).exclude(pk=source.pk):
            try:
                if core.rates_are_stale(source, cur):
                    continue
                got = core.convert_amount(probe, source, cur)
            except Exception:
                continue
            if not got or got <= 0:
                continue
            receive = got * (Decimal("1") - margin)
            if receive <= 0:
                continue
            rate = probe / receive
            regions = by_currency.get(cur.code, [])
            if len(regions) == 1:
                region = regions[0]
                name, flag = names.get(region, cur.name), _flag(region)
            else:
                region, name, flag = "", cur.name, ""
            results.append({"code": cur.code, "symbol": cur.symbol, "name": name, "region": region,
                            "flag": flag, "rate": f"{rate:.4f}" if rate < 100 else f"{rate:.2f}"})
        results.sort(key=lambda r: r["name"])
        data = {"source": {"code": source.code, "symbol": source.symbol}, "results": results}
        cache.set(cache_key, data, 600)
        return Response(data)


class AbroadPeopleView(Base):
    """Pheral users who receive in one currency. The caller's contacts come first."""

    def get(self, request):
        from phonenumbers import country_code_for_region
        code = str(request.query_params.get("code", "")).upper()
        q = str(request.query_params.get("q", "")).strip().lstrip("@").lower()
        target = Currency.objects.filter(code=code, is_active=True).first()
        regions = _regions_by_currency().get(code, [])
        if not target or not regions:
            return Response({"results": []})
        prefixes = {f"+{country_code_for_region(r)}" for r in regions if country_code_for_region(r)}
        phone_q = Q()
        for pre in prefixes:
            phone_q |= Q(phone_number__startswith=pre)
        contact_ids = set(Contact.objects.filter(owner=request.user).values_list("contact_user_id", flat=True))
        users = User.objects.filter(phone_q, is_active=True).exclude(pk=request.user.pk).exclude(pk__in=blocked_ids(request.user))
        if q:
            users = users.filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
        users = list(users.order_by("username")[:200])
        users.sort(key=lambda u: (u.pk not in contact_ids, u.username))
        out = []
        for u in users:
            cur = core.get_default_currency(u)
            if not cur or cur.pk != target.pk:
                continue
            out.append({**user_brief(u), "contact": u.pk in contact_ids})
            if len(out) >= 60:
                break
        return Response({"results": out})


class SendAbroadView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request):
        token = str(request.data.get("quote", "")).strip()
        expired = err("quote_expired", "That rate expired. Get a new rate.")
        quote = cache.get(f"abroad_quote:{token}") if token else None
        if quote is None or quote["user_id"] != request.user.pk:
            return expired
        cache.delete(f"abroad_quote:{token}")
        recipient = User.objects.filter(pk=quote["recipient_id"], is_active=True).first()
        source = Currency.objects.filter(pk=quote["source_id"], is_active=True).first()
        target = Currency.objects.filter(pk=quote["target_id"], is_active=True).first()
        if not recipient or not source or not target:
            return err("invalid", "That payment is no longer available.")
        if blocked_between(request.user, recipient):
            return blocked_response()
        amount, receive, margin = Decimal(quote["amount"]), Decimal(quote["receive"]), Decimal(quote["margin"])
        try:
            with transaction.atomic():
                core.execute_fx_conversion(request.user, source, target, amount, receive, margin)
                txn, conv = core.send_wallet_payment(request.user, recipient, target, receive,
                                                     str(request.data.get("description", ""))[:255])
                pct = core.get_fx_margin_rate() * 100
                txn.metadata = {**(txn.metadata or {}), "abroad": {
                    "source_currency": source.code, "source_symbol": source.symbol, "source_amount": str(amount),
                    "target_currency": target.code, "rate": str((receive + margin) / amount),
                    "fee_percent": str(pct), "fee_target": str(margin),
                    "fee_source": str((amount * pct / 100).quantize(Decimal("1").scaleb(-source.decimal_places))),
                }}
                txn.save(update_fields=["metadata"])
        except core.InsufficientBalance:
            return err("insufficient_balance", f"Insufficient {source.code} wallet balance.", 402)
        return Response({"reference": txn.reference, "conversation_id": conv.pk, "status": txn.status,
                         "sent": str(amount), "from": source.code, "received": str(receive), "to": target.code,
                         "name": recipient.display_name}, status=201)


# ---------------------------------------------------------------- Airtime and data

def _bills_ready(request):
    """Bills are Naira and Nigerian numbers only. Returns (currency, error_response)."""
    cur = core._bill_currency()
    home = core.get_default_currency(request.user)
    if not cur or not home or home.pk != cur.pk:
        return None, err("unavailable", "Airtime and data are only available to Nigerian wallets for now.")
    if not settings.FLW_SECRET_KEY:
        return None, err("unavailable", "Airtime and data are not available right now.", 503)
    return cur, None


def _bill_network(request):
    try:
        pk = int(request.data.get("network"))
    except (TypeError, ValueError):
        return None
    return NetworkProvider.objects.filter(pk=pk, is_active=True).first()


def _bill_response(txn, outcome, flw_reference, done_text):
    if outcome == core.BILL_OK:
        core._complete_bill(txn, flw_reference)
        return Response({"reference": txn.reference, "status": "completed", "message": done_text}, status=201)
    if outcome == core.BILL_FAILED:
        core._refund_failed_bill(txn)
        return err("bill_failed", "That purchase didn't go through. Your wallet has been refunded.")
    return Response({"reference": txn.reference, "status": "pending",
                     "message": "We're confirming this with the network. Your balance is held until it settles."}, status=202)


class BillNetworksView(Base):
    def get(self, request):
        rows = NetworkProvider.objects.filter(is_active=True).order_by("name")
        return Response({"results": [{
            "id": n.pk, "name": n.name, "code": n.code,
            "airtime": bool(n.flutterwave_airtime_biller_code and getattr(n, "flutterwave_airtime_item_code", "")),
            "data": bool(n.flutterwave_data_biller_code),
        } for n in rows]})


class DataPlansView(Base):
    def get(self, request):
        network = NetworkProvider.objects.filter(pk=qint(request, "network"), is_active=True).first()
        if not network:
            return err("not_found", "Network not found.", 404)
        plans = core.fetch_data_plans(network)
        return Response({"results": [{"name": p["name"], "amount": str(p["amount"]), "item_code": p["item_code"]} for p in plans]})


class BuyAirtimeView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request):
        currency, bad = _bills_ready(request)
        if bad:
            return bad
        network = _bill_network(request)
        if not network:
            return err("invalid", "Choose a network.")
        item_code = getattr(network, "flutterwave_airtime_item_code", "")
        if not (network.flutterwave_airtime_biller_code and item_code):
            return err("unavailable", "Airtime isn't set up for this network yet.")
        phone = core._ng_bill_phone(request.data.get("phone_number", ""))
        if not phone:
            return err("invalid", "Enter a valid Nigerian phone number.")
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None or amount < Decimal("50") or amount > Decimal("50000"):
            return err("invalid", "Airtime must be between 50 and 50,000.")
        over = check_daily_limit(request.user, amount, currency)
        if over:
            return over
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, currency, PheralTransaction.TransactionType.AIRTIME,
            description=f"{network.name} airtime - {phone}",
            metadata={"network": network.code, "phone_number": phone},
        )
        if error:
            return err("insufficient_balance", error, 402)
        outcome, flw_reference = core._call_flutterwave_bill(
            biller_code=network.flutterwave_airtime_biller_code, item_code=item_code,
            customer_phone=phone, amount=amount, reference=txn.reference)
        return _bill_response(txn, outcome, flw_reference, f"{currency.symbol}{amount:,.2f} airtime sent to {phone}.")


class BuyDataView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request):
        currency, bad = _bills_ready(request)
        if bad:
            return bad
        network = _bill_network(request)
        if not network or not network.flutterwave_data_biller_code:
            return err("unavailable", "Data bundles aren't set up for this network yet.")
        phone = core._ng_bill_phone(request.data.get("phone_number", ""))
        if not phone:
            return err("invalid", "Enter a valid Nigerian phone number.")
        # The price comes from Flutterwave, never from the phone: the app only says WHICH plan.
        item_code = str(request.data.get("item_code", "")).strip()
        plan = next((p for p in core.fetch_data_plans(network) if p["item_code"] == item_code), None)
        if not plan:
            return err("invalid", "That data plan is no longer available. Pick another.")
        amount = core.parse_amount(plan["amount"])
        if amount is None:
            return err("unavailable", "That data plan is unavailable right now.")
        over = check_daily_limit(request.user, amount, currency)
        if over:
            return over
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, currency, PheralTransaction.TransactionType.DATA,
            description=f"{network.name} {plan['name']} - {phone}",
            metadata={"network": network.code, "phone_number": phone, "plan": plan["name"]},
        )
        if error:
            return err("insufficient_balance", error, 402)
        outcome, flw_reference = core._call_flutterwave_bill(
            biller_code=network.flutterwave_data_biller_code, item_code=item_code,
            customer_phone=phone, amount=amount, reference=txn.reference)
        return _bill_response(txn, outcome, flw_reference, f"{plan['name']} sent to {phone}.")


class BillSyncView(Base):
    """Settles a purchase left pending after a timeout. We ask Flutterwave about OUR reference and never refund on "not found"."""

    def post(self, request, reference):
        txn = PheralTransaction.objects.filter(
            sender=request.user, reference=reference,
            transaction_type__in=[PheralTransaction.TransactionType.AIRTIME, PheralTransaction.TransactionType.DATA]).first()
        if not txn:
            return err("not_found", "Purchase not found.", 404)
        if txn.status == PheralTransaction.Status.PENDING:
            try:
                data = requests.get(f"{core.FLW_API}/bills/{txn.reference}", headers=core._flw_headers(),
                                    proxies=core.flw_proxies(), timeout=15).json()
            except (requests.RequestException, ValueError):
                return err("unavailable", "Couldn't reach the network. Try again shortly.", 502)
            body = data.get("data") if isinstance(data.get("data"), dict) else {}
            flw_status = str(body.get("status") or "").lower()
            if data.get("status") == "success" and flw_status in ("successful", "success", "completed"):
                core._complete_bill(txn, body.get("flw_ref") or body.get("reference") or txn.reference)
            elif data.get("status") == "success" and flw_status in ("failed", "reversed"):
                core._refund_failed_bill(txn)
            txn.refresh_from_db()
        return Response({"reference": txn.reference, "status": core._status_label(txn.status)})


class BanksView(Base):
    def get(self, request):
        cfg = core.fee_config()["withdrawal"]
        return Response({"results": [{"code": b.get("code"), "name": b.get("name")} for b in core.get_nigerian_banks()],
                         "fee": str(core.get_withdrawal_fee()), "fee_tiers": cfg["tiers"], "fee_flat": cfg["flat"]})


class FeesView(Base):
    """What Pheral charges, so the app can show the fee before the user commits."""
    def get(self, request):
        return Response(core.fee_config())


class SavedBankAccountsView(Base):
    def get(self, request):
        rows = BankAccount.objects.filter(user=request.user, is_active=True).order_by("-created_at")
        return Response({"results": [{"id": a.pk, "account_name": a.account_name, "bank_name": a.bank_name,
                                      "bank_code": a.bank_code, "last4": a.account_number[-4:]} for a in rows]})


class ResolveBankView(Base):
    throttle_classes = [MoneyThrottle]

    def get(self, request):
        name, error = core._flw_resolve_account(request.query_params.get("account_number", "").strip(),
                                                request.query_params.get("bank_code", "").strip())
        return err("unresolved", error) if error else Response({"account_name": name})


class DetectBankView(Base):
    """Type an account number, get the bank(s) back with the account name.

    Flutterwave only resolves a name when the bank is known, so we try the most used
    banks in parallel and return those that answer. Names still come only from
    Flutterwave via core._flw_resolve_account. Results are cached briefly."""
    throttle_classes = [MoneyThrottle]
    POPULAR = ("access bank", "guaranty trust", "gtbank", "zenith", "first bank", "united bank for africa", "uba", "opay",
               "paycom", "palmpay", "kuda", "moniepoint", "wema", "sterling", "fidelity", "union bank", "stanbic",
               "fcmb", "first city monument", "polaris", "ecobank", "keystone", "unity bank", "providus", "titan")

    def get(self, request):
        number = request.query_params.get("account_number", "").strip()
        if len(number) != 10 or not number.isdigit():
            return err("invalid", "Enter a valid 10-digit account number.")
        key = f"bank_detect:{number}"
        cached = cache.get(key)
        if cached is not None:
            return Response({"results": cached})
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Bank verification is not configured yet.", 503)
        banks = []
        for b in core.get_nigerian_banks():
            name = (b.get("name") or "").lower()
            if b.get("code") and any(p in name for p in self.POPULAR):
                banks.append(b)
        banks = banks[:30]

        def check(b):
            name, error = core._flw_resolve_account(number, str(b.get("code")))
            return {"bank_code": b.get("code"), "bank_name": b.get("name"), "account_name": name} if name else None

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as pool:
            found = [r for r in pool.map(check, banks) if r]
        cache.set(key, found, 600)
        return Response({"results": found})


class SendToBankView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request):
        currency = core.get_default_currency()          # no user: NGN, the only currency bank transfers support
        if not currency or currency.code.upper() != "NGN" or not settings.FLW_SECRET_KEY:
            return err("unavailable", "Bank transfers are not available right now.", 503)
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None:
            return err("invalid", "Enter a valid amount.")
        over = check_daily_limit(request.user, amount + core.get_withdrawal_fee(amount), currency)
        if over:
            return over
        over = check_monthly_bank_limit(request.user, amount, currency)
        if over:
            return over

        account = BankAccount.objects.filter(user=request.user, is_active=True, pk=request.data.get("bank_account_id") or 0).first()
        if account is None and request.data.get("account_number") and request.data.get("bank_code"):
            account, error = core.get_or_create_verified_bank_account(
                request.user, str(request.data["account_number"]).strip(), str(request.data["bank_code"]).strip(),
                str(request.data.get("bank_name", "")).strip(),
            )
            if error:
                return err("unresolved", error)
        if account is None:
            return err("invalid", "Choose a saved account, or send account_number and bank_code.")

        level, message = core.initiate_bank_transfer(request.user, account, amount, currency, f"Transfer to {account.bank_name}")
        status = {"success": 201, "warning": 202, "error": 400}[level]
        # 202 = submitted but unconfirmed: the balance is held and settles by webhook. The app re-fetches /transactions/.
        return Response({"level": level, "message": message}, status=status)


class LimitsView(Base):
    """What the Pocket screens show: level, limits, how much is used, and the levels ladder."""

    def get(self, request):
        data = pocket_summary(request.user)
        return Response({"limits": data})


class TopUpLinkView(Base):
    """
    Flutterwave's inline popup is web-only. The app gets a hosted payment link to open in an in-app
    browser. Your existing webhook credits the wallet; the app then re-fetches /wallets/.
    """
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        amount = core.parse_amount(request.data.get("amount"))
        currency = Currency.objects.filter(code__iexact=str(request.data.get("currency", "")), is_active=True).first()
        if amount is None or not currency:
            return err("invalid", "Check the amount and currency.")
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Payments are not configured yet.", 503)

        home = core.get_default_currency(request.user)
        if home and home.pk != currency.pk:
            return err("currency_mismatch", f"Your wallet holds {home.code}. You can only add {home.code}.")
        full = check_pocket_room(request.user, amount, currency)
        if full:
            return full
        wallet = core.get_or_create_wallet(request.user, currency)
        fee = core.get_topup_fee(amount, currency)
        txn = PheralTransaction.objects.create(
            sender=request.user, sender_wallet=wallet, transaction_type=PheralTransaction.TransactionType.TOP_UP,
            amount=amount, fee=fee, currency=currency, status=PheralTransaction.Status.PENDING, description="Wallet top-up",
        )
        try:
            body = requests.post(f"{core.FLW_API}/payments", headers=core._flw_headers(), timeout=20, json={
                "tx_ref": txn.reference, "amount": float(amount + fee), "currency": currency.code,
                "redirect_url": request.build_absolute_uri("/api/v1/payments/done/"),
                "customer": {"email": request.user.email or f"{request.user.username}@pheral.app",
                             "name": request.user.display_name, "phonenumber": request.user.phone_number},
            }).json()
            link = body["data"]["link"]
        except Exception:
            logger.exception("Top-up link failed (%s)", txn.reference)
            core._fail_top_up(txn)
            return err("provider_error", "Couldn't start the payment. Try again.", 502)
        return Response({"reference": txn.reference, "link": link, "amount": str(amount), "fee": str(fee), "total": str(amount + fee)})


class TopUpVerifyView(Base):
    """After the in-app browser closes: pass the reference and the transaction_id from the redirect URL."""
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        txn = PheralTransaction.objects.select_related("currency").filter(
            sender=request.user, reference=str(request.data.get("reference", "")),
            transaction_type=PheralTransaction.TransactionType.TOP_UP).first()
        if not txn:
            return err("not_found", "Transaction not found.", 404)
        if txn.status == PheralTransaction.Status.PENDING:
            tid = str(request.data.get("transaction_id") or "")
            if not tid:
                # No id from a redirect (the app pays in an external browser): look the payment up by our reference.
                try:
                    r = requests.get(f"{core.FLW_API}/transactions/verify_by_reference", headers=core._flw_headers(),
                                     params={"tx_ref": txn.reference}, timeout=15).json()
                    tid = str((r.get("data") or {}).get("id") or "")
                except (requests.RequestException, ValueError):
                    tid = ""
            if tid:
                core._verify_flutterwave_transaction(txn, tid)
                txn.refresh_from_db()
        return Response({"status": txn.status})        # "pending" is fine: the webhook may still credit it


def payment_done(request):
    """Plain page the in-app browser lands on after paying. The app watches for this URL and closes the browser."""
    return HttpResponse("<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
                        "<body style='font-family:system-ui;text-align:center;padding:48px'>"
                        "<h2>Payment received</h2><p>You can return to Pheral.</p></body>")


# ============================================================
# GIGS
# ============================================================

class GigsView(Base):
    def get(self, request):
        scope = request.query_params.get("scope", "for-you")
        qs = core._annotate_proximity(core._open_jobs_for(request.user), request.user)
        if scope == "near":
            qs = qs.filter(proximity__lte=1)
        elif scope == "remote":
            qs = qs.filter(is_remote=True)
        jobs = list(qs.order_by("proximity", "-created_at")[:40])
        return Response({"results": [{**serialize_job(j), "proximity": j.proximity} for j in jobs]})

    def post(self, request):
        """Copy of views.create_hire_job's rules."""
        user, d = request.user, request.data
        title = str(d.get("title", "")).strip()[:150]
        amount = core.parse_amount(d.get("budget"))
        currency = Currency.objects.filter(code__iexact=str(d.get("currency", "")), is_active=True).first()
        city = str(d.get("city", "")).strip()[:60].title()
        remote = d.get("is_remote") in (True, "true", "True", 1, "1")
        raw_state = str(d.get("state", "")).strip()
        state = normalize_state(raw_state) if raw_state else guess_state(city)

        problems = {}
        if not title:
            problems["title"] = "Give the job a title."
        if amount is None:
            problems["budget"] = "Enter a valid budget."
        if currency is None:
            problems["currency"] = "Choose a currency."
        if raw_state and not normalize_state(raw_state):
            problems["state"] = "Choose a state from the list."
        elif not state and not remote:
            problems["state"] = "Add where the job is, or mark it as remote."
        if problems:
            return invalid(problems)

        balance = core._wallet_balance(user, currency)
        if core.HIRE_REQUIRE_FUNDS and balance < amount:
            return err("insufficient_balance",
                       f"Top up at least {currency.symbol}{amount - balance:,.2f} more so the worker is guaranteed to be paid.", 402)

        with transaction.atomic():
            job = HireJob.objects.create(employer=user, title=title, description=str(d.get("description", "")).strip()[:2000],
                                         budget=amount, currency=currency, loc_state=state or "", loc_city=city, is_remote=remote)
            job = HireJob.objects.select_related("employer", "currency").get(pk=job.pk)
            transaction.on_commit(lambda: broadcast_job_event("gig_new", job))
        return Response(serialize_job(job), status=201)


def accept_gig(user, job_id):
    """
    Copy of views.accept_hire_job's locked section. First come, first served: the job row is locked,
    so two people tapping at once can never both win. Raises core._GigRefused / HireJob.DoesNotExist.
    """
    with transaction.atomic():
        job = HireJob.objects.select_for_update(of=("self",)).select_related("employer", "currency").get(pk=job_id)

        if job.employer_id == user.pk:
            raise core._GigRefused("own")
        if job.status != HireJob.Status.OPEN:
            raise core._GigRefused("taken" if job.status == HireJob.Status.IN_PROGRESS else "closed")
        if core._wallet_balance(job.employer, job.currency) < job.budget:
            raise core._GigRefused("unfunded")

        job.status = HireJob.Status.IN_PROGRESS
        job.accepted_by = user
        job.accepted_at = timezone.now()
        job.save(update_fields=["status", "accepted_by", "accepted_at", "updated_at"])

        hire_request = HireRequest.objects.filter(job=job, worker=user).first()
        if hire_request:
            hire_request.requester = user
            hire_request.status = HireRequest.Status.ACCEPTED
            hire_request.save(update_fields=["requester", "status", "updated_at"])
        else:
            hire_request = HireRequest.objects.create(job=job, requester=user, worker=user, status=HireRequest.Status.ACCEPTED)

        for pending in (HireRequest.objects.filter(job=job, status=HireRequest.Status.PENDING)
                        .exclude(pk=hire_request.pk).select_related("requester", "worker")):
            pending.status = HireRequest.Status.DECLINED
            pending.save(update_fields=["status", "updated_at"])
            other = pending.requester if pending.requester_id != pending.worker_id else pending.worker
            Notification.objects.create(user=other, notification_type=Notification.NotificationType.HIRE,
                                        title="Hire request closed", body=f'"{job.title}" has been filled.')

        conversation = core.get_or_create_direct_conversation(job.employer, user)
        chat_message = Message.objects.create(conversation=conversation, sender=user,
                                              message_type=Message.MessageType.HIRE, content=f"Accepted: {job.title}")
        conversation.updated_at = timezone.now()
        conversation.save(update_fields=["updated_at"])
        core.push_message(chat_message)

        Notification.objects.create(user=job.employer, notification_type=Notification.NotificationType.HIRE,
                                    title="Your job was accepted", body=f'{core._display(user)} accepted "{job.title}".')

        employer_id, title, job_pk, worker_name = job.employer_id, job.title, job.pk, core._display(user)
        transaction.on_commit(lambda: broadcast_job_event("gig_taken", job))
        transaction.on_commit(lambda: notify_user(employer_id, "gig_accepted", job_id=job_pk, title=title,
                                                  worker=worker_name, conversation_id=conversation.pk))
    return {"conversation_id": conversation.pk, "job_id": job_pk}


class GigAcceptView(Base):
    def post(self, request, pk):
        try:
            return Response(accept_gig(request.user, pk))
        except core._GigRefused as refused:
            return err(refused.reason, core._GIG_REFUSALS.get(refused.reason, "This job can't be accepted."), 409)
        except HireJob.DoesNotExist:
            return err("missing", "That job no longer exists.", 404)


# ============================================================
# FEED
# ============================================================

class FeedView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        qs = (Post.objects.filter(is_deleted=False).select_related("author").order_by("-pk"))
        if request.query_params.get("before"):
            qs = qs.filter(pk__lt=(qint(request, "before") or 0))
        posts = list(qs[:20])
        liked = set(PostLike.objects.filter(user=request.user, post__in=posts).values_list("post_id", flat=True))
        likes = dict(PostLike.objects.filter(post__in=posts).values("post_id").annotate(c=Count("pk")).values_list("post_id", "c"))
        comments = dict(PostComment.objects.filter(post__in=posts).values("post_id").annotate(c=Count("pk")).values_list("post_id", "c"))

        def media(p):
            try:
                return p.media.url if p.media else None
            except Exception:
                return None

        return Response({
            "results": [{"id": p.pk, "author": user_brief(p.author), "content": p.content, "media": media(p),
                         "likes": likes.get(p.pk, 0), "comments": comments.get(p.pk, 0),
                         "liked": p.pk in liked, "created_at": p.created_at.isoformat()} for p in posts],
            "next_before": posts[-1].pk if len(posts) == 20 else None,
        })

    def post(self, request):
        content = str(request.data.get("content", "")).strip()[:5000]
        media = request.FILES.get("media")
        if not content and not media:
            return err("empty", "A post needs some text or media.")
        post = Post.objects.create(author=request.user, content=content, media=media)
        return Response({"id": post.pk}, status=201)


class LikeView(Base):
    def post(self, request, pk):
        post = get_object_or_404(Post, pk=pk, is_deleted=False)
        _, created = PostLike.objects.get_or_create(post=post, user=request.user)
        if not created:
            PostLike.objects.filter(post=post, user=request.user).delete()
        return Response({"liked": created, "likes": post.likes.count()})


class CommentsView(Base):
    def get(self, request, pk):
        rows = PostComment.objects.filter(post_id=pk).select_related("user").order_by("pk")[:100]
        return Response({"results": [{"id": c.pk, "user": user_brief(c.user), "content": c.content,
                                      "created_at": c.created_at.isoformat()} for c in rows]})

    def post(self, request, pk):
        post = get_object_or_404(Post, pk=pk, is_deleted=False)
        content = str(request.data.get("content", "")).strip()[:1000]
        if not content:
            return err("empty", "Write something first.")
        c = PostComment.objects.create(post=post, user=request.user, content=content)
        return Response({"id": c.pk, "count": post.comments.count()}, status=201)


# ============================================================
# NOTIFICATIONS / DEVICES / SOCKET TICKETS
# ============================================================

class NotificationsView(Base):
    def get(self, request):
        rows = Notification.objects.filter(user=request.user).order_by("-pk")[:50]
        return Response({"results": [{"id": n.pk, "type": n.notification_type, "title": n.title, "body": n.body,
                                      "link": n.link, "is_read": n.is_read, "created_at": n.created_at.isoformat()} for n in rows]})

    def post(self, request):                # mark all read
        Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
        return Response(status=204)


class DevicesView(Base):
    def post(self, request):
        token = str(request.data.get("token", "")).strip()
        platform = request.data.get("platform")
        if not token or platform not in (PushDevice.Platform.ANDROID, PushDevice.Platform.IOS):
            return err("invalid", "Send token and platform (android or ios).")
        PushDevice.objects.update_or_create(token=token, defaults={"user": request.user, "platform": platform, "is_active": True})
        return Response(status=204)

    def delete(self, request):
        PushDevice.objects.filter(user=request.user, token=str(request.data.get("token", ""))).update(is_active=False)
        return Response(status=204)


class AppConfigView(Public):
    """
    Lets old installs find out they must update. Public (no login), cheap, and never throttled so a shared
    mobile IP cannot lock people out of it. Set on the server: APP_MIN_VERSION (installs below it are told to
    update; 0 = nobody is forced), APP_LATEST_VERSION (a soft nudge) and APP_UPDATE_URL (where to get the app).
    The numbers are the app's versionCode, which is the GitHub Actions run number of its build.
    """
    throttle_classes = []

    def get(self, request):
        import os

        def num(name):
            try:
                return max(0, int(os.environ.get(name, "0") or 0))
            except ValueError:
                return 0

        return Response({
            "min_version": num("APP_MIN_VERSION"),
            "latest_version": num("APP_LATEST_VERSION"),
            "update_url": os.environ.get("APP_UPDATE_URL", ""),
        })


class WsTicketView(Base):
    """Single-use, 30-second ticket for the WebSocket URL, so the JWT never appears in server logs."""
    def post(self, request):
        ticket = uuid.uuid4().hex
        cache.set(f"wsticket:{ticket}", request.user.pk, 30)
        return Response({"ticket": ticket})


# ============================================================
# WEBSOCKET AUTH FOR THE APP (used from config/asgi.py)
# ============================================================
# Your consumers read scope["user"] from Django sessions, which a native app doesn't have, and the
# app sends no Origin header, so AllowedHostsOriginValidator would reject it. The app connects to
# wss://host/ws/chat/12/?ticket=<from /ws-ticket/>. Browsers keep the existing path.

class TicketAuthMiddleware(BaseMiddleware):
    async def __call__(self, scope, receive, send):
        from urllib.parse import parse_qs
        ticket = (parse_qs(scope.get("query_string", b"").decode()).get("ticket") or [None])[0]
        user_id = None
        if ticket:
            key = f"wsticket:{ticket}"
            user_id = await sync_to_async(cache.get)(key)
            await sync_to_async(cache.delete)(key)          # single use
        scope["user"] = (
            await database_sync_to_async(lambda: User.objects.filter(pk=user_id, is_active=True).first())()
            if user_id else AnonymousUser()
        ) or AnonymousUser()
        return await super().__call__(scope, receive, send)


class WebsocketDispatch:
    def __init__(self, ticket_app, browser_app):
        self.ticket_app, self.browser_app = ticket_app, browser_app

    async def __call__(self, scope, receive, send):
        app = self.ticket_app if b"ticket=" in scope.get("query_string", b"") else self.browser_app
        return await app(scope, receive, send)


# ============================================================
# MOBILE PUSH (Firebase). Uses send_mobile_push() from models.py.
# ============================================================

@receiver(post_save, sender=Notification)
def push_notification(sender, instance, created, **kwargs):
    if created:
        transaction.on_commit(lambda: send_mobile_push(instance.user_id, instance.title, instance.body, instance.link,
                                                          {"kind": instance.notification_type}))


@receiver(post_save, sender=Message)
def push_chat_message(sender, instance, created, **kwargs):
    # Payments and hire cards already create a Notification (pushed above); system lines never push.
    if not created or not instance.sender_id or instance.message_type in ("payment", "hire", "system"):
        return

    def go():
        message = Message.objects.select_related("sender", "conversation").get(pk=instance.pk)
        group = message.conversation.conversation_type == Conversation.ConversationType.GROUP
        who = message.sender.first_name or message.sender.username
        preview = {"image": "📷 Photo", "video": "🎥 Video", "voice": "🎤 Voice message", "file": "📄 Document"}.get(
            message.message_type) or (message.content or "New message")[:120]
        ids = list(ConversationParticipant.objects.filter(conversation=message.conversation, is_muted=False)
                   .exclude(user_id=message.sender_id).values_list("user_id", flat=True))
        if ids:
            extra = {"kind": "chat", "conv": message.conversation_id, "group": "1" if group else "0",
                     "who": who, "text": preview}
            # The push carries the message itself, so the phone can save it the instant the push lands,
            # without another request. Pushes are limited to 4 KB, so a big one is left out and the phone
            # fetches it instead.
            try:
                from .consumers import serialize_message
                packed = json.dumps(serialize_message(message), separators=(",", ":"))
                if len(packed.encode("utf-8")) <= 2600:
                    extra["msg"] = packed
            except Exception:
                pass
            send_mobile_push_many(ids, (message.conversation.name or "Group") if group else who,
                                  f"{who}: {preview}" if group else preview, f"chat:{message.conversation_id}",
                                  extra)

    transaction.on_commit(lambda: core.run_in_background(go))


# ============================================================
# ROUTES  (mount with: path("api/v1/", include("pheral.api")))
# ============================================================

urlpatterns = [
    path("auth/register/", RegisterView.as_view()),
    path("auth/verify/", VerifyView.as_view()),
    path("auth/resend/", ResendView.as_view()),
    path("auth/username/", UsernameCheckView.as_view()),
    path("auth/forgot/", ForgotView.as_view()),
    path("auth/reset/", ResetView.as_view()),
    path("auth/login/", LoginView.as_view()),
    path("auth/refresh/", TokenRefreshView.as_view()),
    path("auth/logout/", LogoutView.as_view()),

    path("me/password/", ChangePasswordView.as_view()),
    path("me/", MeView.as_view()),
    path("me/location/", LocationView.as_view()),
    path("counts/", CountsView.as_view()),

    path("conversations/", ConversationsView.as_view()),
    path("conversations/start/", StartChatView.as_view()),
    path("conversations/<int:pk>/", ConversationDetailView.as_view()),
    path("conversations/<int:pk>/messages/", MessagesView.as_view()),
    path("conversations/delivered/", DeliveredView.as_view()),
    path("conversations/<int:pk>/read/", ReadView.as_view()),
    path("messages/<int:pk>/", MessageDetailView.as_view()),

    path("users/search/", UserSearchView.as_view()),
    path("users/<str:username>/", UserProfileView.as_view()),
    path("contacts/", ContactsView.as_view()),
    path("contacts/user/<str:username>/", ContactDetailView.as_view()),
    path("blocks/", BlocksView.as_view()),
    path("blocks/<str:username>/", BlockDetailView.as_view()),
    path("conversations/<int:pk>/media/", ConversationMediaView.as_view()),
    path("conversations/<int:pk>/clear/", ConversationClearView.as_view()),

    path("currencies/", CurrenciesView.as_view()),
    path("wallets/", WalletsView.as_view()),
    path("transactions/", TransactionsView.as_view()),
    path("transactions/<str:reference>/", TransactionDetailView.as_view()),
    path("send/user/", SendToUserView.as_view()),
    path("send/abroad/quote/", SendAbroadQuoteView.as_view()),
    path("send/abroad/", SendAbroadView.as_view()),
    path("abroad/countries/", AbroadCountriesView.as_view()),
    path("abroad/people/", AbroadPeopleView.as_view()),
    path("bills/networks/", BillNetworksView.as_view()),
    path("bills/data-plans/", DataPlansView.as_view()),
    path("bills/airtime/", BuyAirtimeView.as_view()),
    path("bills/data/", BuyDataView.as_view()),
    path("bills/<str:reference>/sync/", BillSyncView.as_view()),
    path("send/bank/", SendToBankView.as_view()),
    path("limits/", LimitsView.as_view()),
    path("banks/", BanksView.as_view()),
    path("banks/saved/", SavedBankAccountsView.as_view()),
    path("banks/resolve/", ResolveBankView.as_view()),
    path("banks/detect/", DetectBankView.as_view()),
    path("topup/link/", TopUpLinkView.as_view()),
    path("topup/verify/", TopUpVerifyView.as_view()),
    path("payments/done/", payment_done),

    path("gigs/", GigsView.as_view()),
    path("gigs/<int:pk>/accept/", GigAcceptView.as_view()),

    path("feed/", FeedView.as_view()),
    path("feed/<int:pk>/like/", LikeView.as_view()),
    path("feed/<int:pk>/comments/", CommentsView.as_view()),

    path("notifications/", NotificationsView.as_view()),
    path("devices/", DevicesView.as_view()),
    path("ws-ticket/", WsTicketView.as_view()),
    path("app-config/", AppConfigView.as_view()),
    path("fees/", FeesView.as_view()),
]