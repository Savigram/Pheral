"""
Mobile API, part 2: groups, group payments, contacts sync, presence, FX, receipts, bank accounts,
airtime/data, virtual cards and virtual account. Mounted at /api/v1/ next to api.py.

Gigs / hire are deliberately not here.

Conventions are the same as api.py: JSON in and out, errors as {"error": {"code", "message"}},
and every request that moves money needs an `Idempotency-Key` header (a fresh UUID per user action,
re-sent unchanged when the app retries).
"""
import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
import secrets
from django.db.models import Count, F, Max, Q, Sum
from django.http import Http404, HttpResponse
from django.utils.html import escape
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from . import group_ops
from . import views as core
from .api import Base, MoneyThrottle, avatar_of, direct_peer, err, idempotent, invalid, message_json, qint, txn_json, user_brief
from .guards import blocked_between, blocked_ids, blocked_response, check_daily_limit
from .group_ops import GroupError
from .pin_core import requires_pin
from .models import (
    BankAccount, Collection, CollectionPayment, Contact, Conversation, ConversationParticipant, Currency, GroupLedger, GroupLedgerEntry,
    Message, NetworkProvider, Notification, PaymentRequest, PheralTransaction, Receipt, RevenueRecord, SavedPhoneContact, Status, StatusLike, StatusReplyLink, StatusView, User, UserPresence, VirtualAccount, VirtualCard,
    generate_reference,
)

logger = logging.getLogger("pheral")

MAX_GROUP_MEMBERS = 256
ONLINE_WINDOW = timedelta(seconds=90)


class SyncThrottle(UserRateThrottle):
    scope = "sync"


def truthy(value):
    return value in (True, "true", "True", 1, "1")


def group_guard(view):
    """Turns GroupError raised anywhere in a group endpoint into the standard error body."""
    def wrapper(self, request, *args, **kwargs):
        try:
            return view(self, request, *args, **kwargs)
        except GroupError as exc:
            return err(exc.code, exc.message, exc.http)
    wrapper.__name__ = view.__name__
    wrapper.__doc__ = view.__doc__
    return wrapper


# ============================================================
# GROUPS
# ============================================================

def ledger_json(ledger):
    if ledger is None:
        return None
    return {"currency": ledger.currency.code, "symbol": ledger.currency.symbol,
            "balance": str(ledger.balance), "withdrawal_fee": str(ledger.withdrawal_fee),
            "approvals_required": ledger.approvals_required}


def member_json(p):
    return {**user_brief(p.user), "is_admin": p.is_admin, "joined_at": p.joined_at.isoformat()}


def group_json(conversation, participant, members=True):
    try:
        avatar = conversation.avatar.url if conversation.avatar else None
    except Exception:
        avatar = None
    ledger = GroupLedger.objects.select_related("currency").filter(conversation=conversation).first()
    data = {
        "id": conversation.pk, "name": conversation.name, "description": conversation.description,
        "avatar": avatar, "is_admin": participant.is_admin, "ledger": ledger_json(ledger),
        "created_at": conversation.created_at.isoformat(),
        "only_admins_post": conversation.only_admins_post,
        "ai_enabled": conversation.ai_enabled,
        "invite_code": conversation.invite_code if participant.is_admin else None,
        "is_class": conversation.is_class, "school": conversation.school, "department": conversation.department,
        "level": conversation.level, "class_session": conversation.class_session,
    }
    rows = list(ConversationParticipant.objects.filter(conversation=conversation)
                .select_related("user").order_by("-is_admin", "joined_at"))
    data["member_count"] = len(rows)
    if members:
        data["members"] = [member_json(p) for p in rows]
    return data


CLASS_LEVELS = ("100L", "200L", "300L", "400L", "500L", "600L")


def class_fields(data, required):
    """Reads is_class / school / department / level / class_session from a request body.
    Returns ({field: value}, None) or (None, {field: message}). A class group needs a school and a level."""
    raw = data.get("is_class")
    is_class = raw is True or str(raw).lower() in ("true", "1", "yes", "on")
    out = {"is_class": is_class}
    if not is_class:
        out.update({"school": "", "department": "", "level": "", "class_session": ""})
        return out, None
    school = str(data.get("school", "")).strip()[:120]
    level = str(data.get("level", "")).strip().upper()[:20]
    problems = {}
    if required and not school:
        problems["school"] = "Add your school."
    if required and level not in CLASS_LEVELS:
        problems["level"] = "Pick your level."
    if problems:
        return None, problems
    out.update({"school": school, "department": str(data.get("department", "")).strip()[:120],
                "level": level, "class_session": str(data.get("class_session", "")).strip()[:20]})
    return out, None


def _users_from(usernames):
    names = [str(n).lstrip("@").strip() for n in (usernames or []) if str(n).strip()]
    found, missing = [], []
    for name in dict.fromkeys(n.lower() for n in names):
        user = User.objects.filter(username__iexact=name, is_active=True).first()
        (found if user else missing).append(user or name)
    return found, missing


class GroupsView(Base):
    def get(self, request):
        parts = (ConversationParticipant.objects.filter(
                    user=request.user, conversation__is_active=True,
                    conversation__conversation_type=Conversation.ConversationType.GROUP)
                 .select_related("conversation").order_by("-conversation__updated_at"))
        return Response({"results": [group_json(p.conversation, p, members=False) for p in parts]})

    def post(self, request):
        name = str(request.data.get("name", "")).strip()[:100]
        if not name:
            return invalid({"name": "Give the group a name."})
        usernames = request.data.get("usernames") or []
        if not isinstance(usernames, list):
            return invalid({"usernames": "Send a list of usernames."})
        if len(usernames) > MAX_GROUP_MEMBERS:
            return err("too_many", f"A group can have at most {MAX_GROUP_MEMBERS} members.")
        users, missing = _users_from(usernames)
        users = [u for u in users if u.pk != request.user.pk]
        currency = core.get_default_currency(request.user)
        klass, problems = class_fields(request.data, required=True)
        if problems:
            return invalid(problems)

        with transaction.atomic():
            conversation = Conversation.objects.create(
                conversation_type=Conversation.ConversationType.GROUP, name=name,
                description=str(request.data.get("description", "")).strip()[:1000], created_by=request.user, **klass)
            mine = ConversationParticipant.objects.create(conversation=conversation, user=request.user, is_admin=True)
            ConversationParticipant.objects.bulk_create(
                [ConversationParticipant(conversation=conversation, user=u) for u in users])
            if currency:
                GroupLedger.objects.create(conversation=conversation, currency=currency)
        group_ops.system_message(conversation, request.user, f"@{request.user.username} created the group")
        return Response({**group_json(conversation, mine), "not_found": missing}, status=201)


class GroupDetailView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @group_guard
    def get(self, request, pk):
        conversation, participant = group_ops.get_group(request.user, pk)
        return Response(group_json(conversation, participant))

    @group_guard
    def patch(self, request, pk):
        conversation, participant = group_ops.get_group(request.user, pk, admin=True)
        changed = []
        if "name" in request.data:
            name = str(request.data["name"]).strip()[:100]
            if not name:
                return invalid({"name": "Give the group a name."})
            conversation.name = name
            changed.append("name")
        if "description" in request.data:
            conversation.description = str(request.data["description"]).strip()[:1000]
            changed.append("description")
        if "only_admins_post" in request.data:
            raw = request.data["only_admins_post"]
            conversation.only_admins_post = raw is True or str(raw).lower() in ("true", "1", "yes", "on")
            changed.append("only_admins_post")
        if "ai_enabled" in request.data:
            raw = request.data["ai_enabled"]
            want = raw is True or str(raw).lower() in ("true", "1", "yes", "on")
            if want != conversation.ai_enabled:
                conversation.ai_enabled = want
                changed.append("ai_enabled")
                group_ops.system_message(conversation, request.user,
                                         f"@{request.user.username} turned Pheral AI on. Members can tag @Pheral AI, and the tagged message and recent messages are sent to an outside AI service."
                                         if want else f"@{request.user.username} turned Pheral AI off")
        if "is_class" in request.data:
            klass, problems = class_fields(request.data, required=True)
            if problems:
                return invalid(problems)
            for key, value in klass.items():
                setattr(conversation, key, value)
            changed += list(klass.keys())
        photo = request.FILES.get("avatar")
        if photo:
            if not (photo.content_type or "").startswith("image/"):
                return invalid({"avatar": "Pick a photo."})
            if photo.size > 8 * 1024 * 1024:
                return invalid({"avatar": "Keep the photo under 8MB."})
            conversation.avatar = photo
            changed.append("avatar")
        elif str(request.data.get("remove_avatar", "")).lower() in ("true", "1", "yes"):
            conversation.avatar = None
            changed.append("avatar")
        if changed:
            conversation.save(update_fields=changed + ["updated_at"])
        if "avatar" in changed:
            group_ops.system_message(conversation, request.user,
                                     f"@{request.user.username} changed the group photo" if conversation.avatar
                                     else f"@{request.user.username} removed the group photo")
        return Response(group_json(conversation, participant))


class GroupInviteView(Base):
    """Admins make, reset or switch off the group's invite link."""

    @group_guard
    def post(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        reset = str(request.data.get("reset", "")).lower() in ("true", "1", "yes")
        if not conversation.invite_code or reset:
            for _ in range(5):
                code = secrets.token_urlsafe(9).replace("_", "x").replace("-", "y")[:12]
                if not Conversation.objects.filter(invite_code=code).exists():
                    conversation.invite_code = code
                    conversation.save(update_fields=["invite_code"])
                    break
        return Response({"code": conversation.invite_code})

    @group_guard
    def delete(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        conversation.invite_code = None
        conversation.save(update_fields=["invite_code"])
        return Response(status=204)


def _group_by_code(code):
    code = str(code or "").strip()
    if not code:
        return None
    return Conversation.objects.filter(invite_code=code, conversation_type=Conversation.ConversationType.GROUP,
                                       is_active=True).first()


class GroupInvitePreviewView(Base):
    """What someone sees before they tap Join."""

    def get(self, request, code):
        conversation = _group_by_code(code)
        if conversation is None:
            return err("invalid_link", "This invite link isn't valid any more.", 404)
        try:
            avatar = conversation.avatar.url if conversation.avatar else None
        except Exception:
            avatar = None
        members = ConversationParticipant.objects.filter(conversation=conversation)
        return Response({
            "name": conversation.name, "description": conversation.description, "avatar": avatar,
            "member_count": members.count(), "already_member": members.filter(user=request.user).exists(),
            "conversation_id": conversation.pk if members.filter(user=request.user).exists() else None,
        })


class GroupJoinView(Base):
    throttle_classes = [UserRateThrottle]

    def post(self, request):
        conversation = _group_by_code(request.data.get("code"))
        if conversation is None:
            return err("invalid_link", "This invite link isn't valid any more.", 404)
        with transaction.atomic():
            conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
            mine = ConversationParticipant.objects.filter(conversation=conversation, user=request.user).first()
            if mine is None:
                if ConversationParticipant.objects.filter(conversation=conversation).count() >= MAX_GROUP_MEMBERS:
                    return err("too_many", f"This group is full ({MAX_GROUP_MEMBERS} members).")
                mine = ConversationParticipant.objects.create(conversation=conversation, user=request.user)
                joined = True
            else:
                joined = False
        if joined:
            group_ops.system_message(conversation, request.user, f"@{request.user.username} joined using the invite link")
        return Response(group_json(conversation, mine), status=201 if joined else 200)


def join_page(request, code):
    """A plain web page behind the shared link: opens Pheral if it is installed."""
    conversation = _group_by_code(code)
    name = escape(conversation.name) if conversation else ""
    safe = escape(str(code))
    if conversation:
        title, line = f"Join {name} on Pheral", f"You were invited to <b>{name}</b>. Tap the button to open Pheral and join."
        button = f'<a class="btn" href="intent://join/{safe}#Intent;scheme=pheral;package=com.pheral.app;end">Open in Pheral</a>'
    else:
        title, line, button = "Link not valid", "This invite link isn't valid any more. Ask the group admin for a new one.", ""
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title><style>body{{font-family:Inter,system-ui,sans-serif;background:#fff;color:#141414;margin:0;"
        "display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}.c{max-width:340px;padding:24px}"
        "h1{font-size:22px;font-weight:600;margin:0 0 10px}p{color:#6E6E73;font-size:15px;line-height:1.5}"
        ".btn{display:inline-block;margin:18px 0 6px;background:#FF6B1A;color:#fff;padding:14px 26px;border-radius:26px;"
        "text-decoration:none;font-weight:500}.s{font-size:13px}</style></head><body><div class='c'>"
        f"<h1>{title}</h1><p>{line}</p>{button}<p class='s'>Don't have Pheral yet? Install it from your invite, then open this link again.</p>"
        "</div></body></html>"
    )
    return HttpResponse(html)


class GroupMembersView(Base):
    @group_guard
    def post(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        usernames = request.data.get("usernames")
        if usernames is None and request.data.get("username"):
            usernames = [request.data["username"]]
        if not isinstance(usernames, list) or not usernames:
            return invalid({"usernames": "Send at least one username."})
        users, missing = _users_from(usernames)
        current = ConversationParticipant.objects.filter(conversation=conversation).count()
        added = []
        for user in users:
            if current + len(added) >= MAX_GROUP_MEMBERS:
                return err("too_many", f"A group can have at most {MAX_GROUP_MEMBERS} members.")
            _, created = ConversationParticipant.objects.get_or_create(conversation=conversation, user=user)
            if created:
                added.append(user)
        if added:
            names = ", ".join(f"@{u.username}" for u in added)
            group_ops.system_message(conversation, request.user, f"@{request.user.username} added {names}")
        return Response({"added": [user_brief(u) for u in added], "not_found": missing}, status=201 if added else 200)


class GroupMemberDetailView(Base):
    @group_guard
    def delete(self, request, pk, username):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        target = get_object_or_404(ConversationParticipant.objects.select_related("user"),
                                   conversation=conversation, user__username__iexact=username)
        if target.user_id == request.user.pk:
            return err("self", 'Use "Leave group" to remove yourself.')
        target.delete()
        group_ops.system_message(conversation, request.user, f"@{request.user.username} removed @{target.user.username}")
        return Response(status=204)


class GroupAdminToggleView(Base):
    @group_guard
    def post(self, request, pk, username):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        with transaction.atomic():
            admins = list(ConversationParticipant.objects.select_for_update()
                          .filter(conversation=conversation, is_admin=True))
            target = get_object_or_404(ConversationParticipant.objects.select_related("user"),
                                       conversation=conversation, user__username__iexact=username)
            if target.is_admin and len(admins) <= 1:
                return err("last_admin", "A group needs at least one admin.")
            if target.is_admin:
                # Withdrawals can need several admins: never leave fewer admins than the group asks for.
                ledger = getattr(conversation, "group_ledger", None)
                needed = getattr(ledger, "approvals_required", 1) or 1
                if len(admins) - 1 < needed:
                    return err("needs_admins", f"This group needs {needed} admins to approve withdrawals. Lower that first.", 409)
            target.is_admin = not target.is_admin
            target.save(update_fields=["is_admin"])
        # Said in the chat so every member can see who got, or lost, admin rights.
        group_ops.system_message(
            conversation, request.user,
            f"@{request.user.username} made @{target.user.username} an admin" if target.is_admin
            else f"@{request.user.username} removed @{target.user.username} as admin")
        return Response(member_json(target))


class GroupLeaveView(Base):
    @group_guard
    def post(self, request, pk):
        conversation, participant = group_ops.get_group(request.user, pk)
        with transaction.atomic():
            if participant.is_admin:
                others = ConversationParticipant.objects.filter(conversation=conversation).exclude(pk=participant.pk)
                if not others.filter(is_admin=True).exists():
                    successor = others.order_by("joined_at").first()
                    if successor:
                        successor.is_admin = True
                        successor.save(update_fields=["is_admin"])
            participant.delete()
        group_ops.system_message(conversation, request.user, f"@{request.user.username} left")
        return Response(status=204)


def ledger_currency(user, conversation):
    return group_ops.ensure_ledger(conversation, user).currency


class GroupContributeView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    @group_guard
    def post(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk)
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None:
            return invalid({"amount": "Enter a valid amount."})
        over = check_daily_limit(request.user, amount, ledger_currency(request.user, conversation))
        if over:
            return over
        txn, message, ledger = group_ops.contribute(request.user, conversation, amount)
        return Response({"reference": txn.reference, "group_balance": str(ledger.balance),
                         "message": message_json(message, request.user)}, status=201)


class GroupWithdrawView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    @group_guard
    def post(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None:
            return invalid({"amount": "Enter a valid amount."})
        if group_ops.ensure_ledger(conversation, request.user).approvals_required > 1:
            req = group_ops.request_withdrawal(request.user, conversation, amount, str(request.data.get("note", "")).strip())
            return Response({"pending": True, "request_id": req.pk, "required": req.required,
                             "message": message_json(req.message, request.user)}, status=202)
        txn, message, ledger = group_ops.withdraw(request.user, conversation, amount)
        return Response({"reference": txn.reference, "fee": str(txn.fee), "group_balance": str(ledger.balance),
                         "message": message_json(message, request.user)}, status=201)


class GroupLedgerView(Base):
    @group_guard
    def get(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk)
        ledger = GroupLedger.objects.select_related("currency").filter(conversation=conversation).first()
        if ledger is None:
            return Response({"ledger": None, "results": [], "next_before": None})
        qs = GroupLedgerEntry.objects.filter(ledger=ledger).select_related("user").order_by("-pk")
        before = qint(request, "before")
        if before:
            qs = qs.filter(pk__lt=before)
        page = list(qs[:30])
        return Response({
            "ledger": ledger_json(ledger),
            "results": [{"id": e.pk, "type": e.entry_type, "amount": str(e.amount), "description": e.description,
                         "user": user_brief(e.user), "created_at": e.created_at.isoformat()} for e in page],
            "next_before": page[-1].pk if len(page) == 30 else None,
        })


# ============================================================
# CONTACTS SYNC / PRESENCE
# ============================================================

class ContactsSyncView(Base):
    """Body: {"contacts": [{"name": "Zoe", "phone": "08012345678"}]}. Max 2000 per call."""
    throttle_classes = [SyncThrottle]

    def post(self, request):
        incoming = request.data.get("contacts", [])
        if not isinstance(incoming, list):
            return err("invalid", "Contacts must be a list.")
        if len(incoming) > core.MAX_SYNC_CONTACTS:
            return err("too_many", f"Too many contacts (max {core.MAX_SYNC_CONTACTS}).")

        region = core.region_for_user(request.user)
        device, invalid_count = {}, 0
        for item in incoming:
            if not isinstance(item, dict):
                continue
            phone = core.normalize_phone_number(str(item.get("phone", "")), region)
            if not phone:
                invalid_count += 1
                continue
            device.setdefault(phone, str(item.get("name", "")).strip()[:100])

        users = {u.phone_number: u for u in
                 User.objects.filter(phone_number__in=list(device), is_active=True).exclude(pk=request.user.pk)}
        existing = {c.contact_user_id: c for c in
                    Contact.objects.filter(owner=request.user, contact_user_id__in=[u.pk for u in users.values()])}

        create, update, matched = [], [], []
        for phone, user in users.items():
            name = device[phone]
            contact = existing.get(user.pk)
            if contact is None:
                contact = Contact(owner=request.user, contact_user=user, phone_number=phone, nickname=name)
                create.append(contact)
            elif name and contact.nickname != name:
                contact.nickname = name
                update.append(contact)
            matched.append({**user_brief(user), "nickname": contact.nickname or name})

        with transaction.atomic():
            Contact.objects.bulk_create(create, ignore_conflicts=True)
            if update:
                Contact.objects.bulk_update(update, ["nickname"])

        invite = [{"name": n, "phone": p} for p, n in device.items() if p not in users]
        return Response({"matched": matched, "not_on_pheral": invite, "matched_count": len(matched),
                         "not_on_pheral_count": len(invite), "invalid_count": invalid_count})


class SavedPhoneContactsView(Base):
    """Numbers you saved inside Pheral that are not on Pheral yet. GET lists them, POST {name, phone} saves one,
    DELETE ?phone= removes one. Only what you save here is stored, never your whole address book."""

    def get(self, request):
        rows = SavedPhoneContact.objects.filter(owner=request.user).order_by("name")[:2000]
        return Response({"results": [{"name": r.name, "phone": r.phone_number} for r in rows]})

    def post(self, request):
        region = core.region_for_user(request.user)
        phone = core.normalize_phone_number(str(request.data.get("phone", "")), region)
        name = str(request.data.get("name", "")).strip()[:100]
        if not phone or not name:
            return err("invalid", "Enter a name and a valid phone number.")
        if SavedPhoneContact.objects.filter(owner=request.user).count() >= 2000:
            return err("too_many", "You have saved too many contacts.")
        SavedPhoneContact.objects.update_or_create(owner=request.user, phone_number=phone, defaults={"name": name})
        return Response({"name": name, "phone": phone}, status=201)

    def delete(self, request):
        region = core.region_for_user(request.user)
        phone = core.normalize_phone_number(str(request.query_params.get("phone", "")), region)
        if phone:
            SavedPhoneContact.objects.filter(owner=request.user, phone_number=phone).delete()
        return Response(status=204)


class PresenceView(Base):
    """
    POST {"online": true|false}: the app sends true on foreground (and every ~60s), false on background.
    GET ?ids=1,2,3: presence of people you share a chat with. Anyone else comes back offline with no
    last-seen, so this can't be used to track strangers.
    """

    def post(self, request):
        online = truthy(request.data.get("online", True))
        now = timezone.now()
        UserPresence.objects.update_or_create(user=request.user, defaults={"is_online": online, "last_seen_at": now})
        return Response({"online": online})

    def get(self, request):
        try:
            ids = [int(x) for x in request.query_params.get("ids", "").split(",") if x.strip()][:100]
        except ValueError:
            return err("invalid", "ids must be a comma-separated list of numbers.")
        shared = set(ConversationParticipant.objects.filter(
            conversation__participants__user=request.user, user_id__in=ids).values_list("user_id", flat=True))
        rows = {p.user_id: p for p in UserPresence.objects.filter(user_id__in=shared)}
        now = timezone.now()
        out = []
        for uid in ids:
            p = rows.get(uid)
            fresh = bool(p and p.is_online and p.last_seen_at and now - p.last_seen_at < ONLINE_WINDOW)
            out.append({"user_id": uid, "online": fresh,
                        "last_seen_at": p.last_seen_at.isoformat() if p and p.last_seen_at else None})
        return Response({"results": out})


# ============================================================
# FX / RECEIPTS
# ============================================================

class FxQuoteView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        return err("unavailable", "Each wallet holds your own currency. To pay someone in another currency, use Send abroad.")
        from_code = str(request.data.get("from", "")).strip().upper()
        to_code = str(request.data.get("to", "")).strip().upper()
        amount = core.parse_amount(request.data.get("amount"))
        if not from_code or not to_code or from_code == to_code:
            return err("invalid", "Choose two different currencies.")
        if amount is None:
            return invalid({"amount": "Enter a valid amount."})
        source = Currency.objects.filter(code__iexact=from_code, is_active=True).first()
        target = Currency.objects.filter(code__iexact=to_code, is_active=True).first()
        if not source or not target:
            return err("invalid", "Select valid currencies.")
        if core.get_or_create_wallet(request.user, source).balance < amount:
            return err("insufficient_balance", "That is more than your available balance.", 402)
        try:
            receive, margin = core.build_fx_quote(request.user, source, target, amount)
        except ValueError as exc:
            if str(exc) == "too_small":
                return err("too_small", "That amount is too small to convert.")
            if str(exc) == "stale_rate":
                return err("no_rate", "Rates are being updated. Try again in a few minutes.", 503)
            return err("no_rate", "No exchange rate is available for that pair.")

        token = uuid.uuid4().hex
        cache.set(f"fx_quote:{token}", {
            "user_id": request.user.pk, "source_id": source.pk, "target_id": target.pk,
            "amount": str(amount), "receive": str(receive), "margin": str(margin),
        }, core.FX_QUOTE_TTL_SECONDS)
        return Response({"quote": token, "from": source.code, "to": target.code, "pay": str(amount),
                         "receive": str(receive), "rate": str(receive / amount),
                         "expires_in": core.FX_QUOTE_TTL_SECONDS})


class FxConvertView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    def post(self, request):
        return err("unavailable", "Each wallet holds your own currency. To pay someone in another currency, use Send abroad.")
        token = str(request.data.get("quote", "")).strip()
        if not token:
            return err("invalid", "Missing quote.")
        expired = err("quote_expired", "That rate expired. Get a new rate.")
        quote = cache.get(f"fx_quote:{token}")
        if quote is None:
            done = cache.get(f"fx_quote_done:{token}")
            if done and done.get("user_id") == request.user.pk:
                return Response({"already_done": True, **done["result"]})
            return expired
        cache.delete(f"fx_quote:{token}")            # single use, even if two taps race
        if quote["user_id"] != request.user.pk:
            return expired
        source = Currency.objects.filter(pk=quote["source_id"], is_active=True).first()
        target = Currency.objects.filter(pk=quote["target_id"], is_active=True).first()
        if not source or not target:
            return err("invalid", "That rate is no longer available.")
        amount, receive, margin = Decimal(quote["amount"]), Decimal(quote["receive"]), Decimal(quote["margin"])
        try:
            core.execute_fx_conversion(request.user, source, target, amount, receive, margin)
        except core.InsufficientBalance:
            return err("insufficient_balance", f"Insufficient {source.code} wallet balance.", 402)
        result = {
            "from": source.code, "to": target.code, "sent": str(amount), "received": str(receive),
            "source_balance": str(core.get_or_create_wallet(request.user, source).balance),
            "target_balance": str(core.get_or_create_wallet(request.user, target).balance),
        }
        cache.set(f"fx_quote_done:{token}", {"user_id": request.user.pk, "result": result}, 300)
        return Response(result, status=201)


class ReceiptView(Base):
    def get(self, request, reference):
        r = get_object_or_404(Receipt.objects.select_related("transaction", "payer", "recipient", "currency"),
                              Q(payer=request.user) | Q(recipient=request.user), reference=reference)
        return Response({
            "reference": r.reference, "amount": str(r.amount), "currency": r.currency.code,
            "symbol": r.currency.symbol, "description": r.description, "created_at": r.created_at.isoformat(),
            "payer": user_brief(r.payer), "recipient": user_brief(r.recipient),
            "transaction": txn_json(r.transaction, request.user),
        })


# ============================================================
# BANK ACCOUNTS / WITHDRAWAL SYNC
# ============================================================

def bank_account_json(a):
    return {"id": a.pk, "account_name": a.account_name, "bank_name": a.bank_name,
            "bank_code": a.bank_code, "last4": a.account_number[-4:]}


class BankAccountsView(Base):
    """The name on the account always comes from Flutterwave, never from the app."""
    throttle_classes = [MoneyThrottle]

    def post(self, request):
        number = str(request.data.get("account_number", "")).strip()
        code = str(request.data.get("bank_code", "")).strip()
        if not number or not code:
            return invalid({"account_number": "Required.", "bank_code": "Required."})
        account, error = core.get_or_create_verified_bank_account(
            request.user, number, code, str(request.data.get("bank_name", "")).strip())
        if error:
            return err("unresolved", error)
        return Response(bank_account_json(account), status=201)


class BankAccountDetailView(Base):
    def delete(self, request, pk):
        account = get_object_or_404(BankAccount, pk=pk, user=request.user, is_active=True)
        account.is_active = False
        account.save(update_fields=["is_active"])
        return Response(status=204)


class WithdrawalSyncView(Base):
    """Settles a bank transfer left PENDING. Never refunds just because Flutterwave doesn't know it yet."""
    throttle_classes = [MoneyThrottle]

    def post(self, request, reference):
        txn = PheralTransaction.objects.filter(
            sender=request.user, reference=reference,
            transaction_type=PheralTransaction.TransactionType.WITHDRAWAL).first()
        if not txn:
            return err("not_found", "Transfer not found.", 404)
        if txn.status != PheralTransaction.Status.PENDING:
            return Response({"status": core._status_label(txn.status)})
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Bank transfers are not available right now.", 503)
        try:
            flw = core._fetch_transfer(txn)
        except (requests.RequestException, ValueError):
            logger.exception("Could not sync transfer %s", reference)
            return err("provider_unreachable", "Could not reach the payment network.", 502)
        if not flw:
            return Response({"status": "pending"})
        result = core.settle_withdrawal(reference, flw.get("status"), flw.get("id"))
        return Response({"status": result or "pending"})


# ============================================================
# AIRTIME / DATA
# ============================================================

def network_json(n):
    try:
        logo = n.logo.url if n.logo else None
    except Exception:
        logo = None
    return {"id": n.pk, "name": n.name, "code": n.code, "logo": logo,
            "airtime": bool(n.flutterwave_airtime_biller_code and n.flutterwave_airtime_item_code),
            "data": bool(n.flutterwave_data_biller_code)}


class NetworksView(Base):
    def get(self, request):
        return Response({"results": [network_json(n) for n in NetworkProvider.objects.filter(is_active=True)]})


class DataPlansView(Base):
    def get(self, request, pk):
        network = get_object_or_404(NetworkProvider, pk=pk, is_active=True)
        return Response({"results": core.fetch_data_plans(network)})


def record_bill_revenue(txn):
    """Records your estimated commission on a completed airtime/data sale (BILL_COMMISSION_PERCENT of the amount)."""
    from decimal import Decimal, InvalidOperation
    try:
        pct = Decimal(str(getattr(settings, "BILL_COMMISSION_PERCENT", "0") or "0"))
    except InvalidOperation:
        return
    if pct <= 0 or RevenueRecord.objects.filter(transaction=txn,
                                                revenue_type=RevenueRecord.RevenueType.BILL_COMMISSION).exists():
        return
    earned = (txn.amount * pct / Decimal("100")).quantize(Decimal("0.01"))
    if earned > 0:
        RevenueRecord.objects.create(user_id=txn.sender_id, revenue_type=RevenueRecord.RevenueType.BILL_COMMISSION,
                                     amount=earned, currency_id=txn.currency_id, transaction=txn,
                                     description=f"Commission on {txn.transaction_type}")


def _bill_response(txn, outcome, flw_reference, success_message):
    """OK -> 201. FAILED -> refunded, 400. UNKNOWN -> money held, 202, the app polls the sync endpoint."""
    if outcome == core.BILL_OK:
        core._complete_bill(txn, flw_reference)
        record_bill_revenue(txn)
        return Response({"status": "completed", "reference": txn.reference, "message": success_message}, status=201)
    if outcome == core.BILL_FAILED:
        core._refund_failed_bill(txn)
        return Response({"status": "failed", "reference": txn.reference,
                         "message": "Purchase failed. Your wallet has been refunded."}, status=400)
    return Response({"status": "pending", "reference": txn.reference,
                     "message": "We're still confirming this purchase. Your balance is on hold until it settles."},
                    status=202)


class _BillBase(Base):
    throttle_classes = [MoneyThrottle]

    def prepare(self, request):
        """(currency, network, phone, None) or (None, None, None, error response)."""
        currency = core._bill_currency()
        if not currency:
            return None, None, None, err("unavailable", "This isn't available right now.", 503)
        if not settings.FLW_SECRET_KEY:
            return None, None, None, err("unavailable", "Bill payments are not configured yet.", 503)
        network = NetworkProvider.objects.filter(pk=request.data.get("network_id") or 0, is_active=True).first()
        if not network:
            return None, None, None, invalid({"network_id": "Select a network."})
        phone = core._ng_bill_phone(str(request.data.get("phone_number", "")))
        if not phone:
            return None, None, None, invalid({"phone_number": "Only Nigerian phone numbers are supported."})
        return currency, network, phone, None


class AirtimeView(_BillBase):
    @requires_pin
    @idempotent
    def post(self, request):
        currency, network, phone, bad = self.prepare(request)
        if bad:
            return bad
        if not (network.flutterwave_airtime_biller_code and network.flutterwave_airtime_item_code):
            return err("unavailable", "Airtime isn't set up for this network yet.", 503)
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None:
            return invalid({"amount": "Enter a valid amount."})
        over = check_daily_limit(request.user, amount, currency)
        if over:
            return over
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, currency, PheralTransaction.TransactionType.AIRTIME,
            description=f"{network.name} airtime - {phone}", metadata={"network": network.code, "phone_number": phone})
        if error:
            return err("insufficient_balance", error, 402)
        outcome, ref = core._call_flutterwave_bill(
            biller_code=network.flutterwave_airtime_biller_code, item_code=network.flutterwave_airtime_item_code,
            customer_phone=phone, amount=amount, reference=txn.reference)
        return _bill_response(txn, outcome, ref, f"{currency.symbol}{amount:,.2f} airtime sent to {phone}.")


class DataBundleView(_BillBase):
    @requires_pin
    @idempotent
    def post(self, request):
        currency, network, phone, bad = self.prepare(request)
        if bad:
            return bad
        if not network.flutterwave_data_biller_code:
            return err("unavailable", "Data bundles aren't set up for this network yet.", 503)
        # The app only says WHICH plan. Price and name always come from Flutterwave.
        item_code = str(request.data.get("item_code", "")).strip()
        plan = next((p for p in core.fetch_data_plans(network) if p["item_code"] == item_code), None)
        if not plan:
            return err("plan_unavailable", "That data plan is no longer available. Pick another.")
        amount = core.parse_amount(plan["amount"])
        if amount is None:
            return err("plan_unavailable", "That data plan is unavailable right now.")
        over = check_daily_limit(request.user, amount, currency)
        if over:
            return over
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, currency, PheralTransaction.TransactionType.DATA,
            description=f"{network.name} {plan['name']} - {phone}",
            metadata={"network": network.code, "phone_number": phone, "plan": plan["name"]})
        if error:
            return err("insufficient_balance", error, 402)
        outcome, ref = core._call_flutterwave_bill(
            biller_code=network.flutterwave_data_biller_code, item_code=item_code,
            customer_phone=phone, amount=amount, reference=txn.reference)
        return _bill_response(txn, outcome, ref, f"{plan['name']} sent to {phone}.")


class BillSyncView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request, reference):
        txn = PheralTransaction.objects.filter(
            sender=request.user, reference=reference,
            transaction_type__in=[PheralTransaction.TransactionType.AIRTIME,
                                  PheralTransaction.TransactionType.DATA]).first()
        if not txn:
            return err("not_found", "Purchase not found.", 404)
        if txn.status != PheralTransaction.Status.PENDING:
            return Response({"status": core._status_label(txn.status)})
        try:
            data = requests.get(f"{core.FLW_API}/bills/{txn.reference}", headers=core._flw_headers(),
                                timeout=15).json()
        except (requests.RequestException, ValueError):
            return err("provider_unreachable", "Could not reach the payment network.", 502)
        body = data.get("data") if isinstance(data.get("data"), dict) else {}
        flw_status = str(body.get("status") or "").lower()
        if data.get("status") == "success" and flw_status in ("successful", "success", "completed"):
            core._complete_bill(txn, body.get("flw_ref") or body.get("reference") or txn.reference)
            record_bill_revenue(txn)
        elif data.get("status") == "success" and flw_status in ("failed", "reversed"):
            core._refund_failed_bill(txn)
        # anything else, including "not found": stay pending, never refund on silence
        txn.refresh_from_db()
        return Response({"status": core._status_label(txn.status)})


# ============================================================
# VIRTUAL CARDS
# ============================================================
#
# Safer ordering than the web views: the wallet is debited FIRST into a PENDING transaction, then the
# card issuer is called, so concurrent taps can't spend the same dollars twice and no database lock is
# held during a slow HTTP call. Definite "no" -> refund. Timeout / 5xx -> stays PENDING (money held).

def _flw_call(method, endpoint, **kwargs):
    """(core.BILL_OK | BILL_FAILED | BILL_UNKNOWN, response body dict)."""
    try:
        response = requests.request(method, f"{core.FLW_API}{endpoint}", headers=core._flw_headers(),
                                    proxies=core.flw_proxies(), timeout=20, **kwargs)
    except requests.RequestException:
        logger.exception("Flutterwave %s %s failed to complete", method, endpoint)
        return core.BILL_UNKNOWN, {}
    if response.status_code >= 500:
        return core.BILL_UNKNOWN, {}
    try:
        data = response.json()
    except ValueError:
        return core.BILL_UNKNOWN, {}
    if data.get("status") == "success":
        return core.BILL_OK, data
    return core.BILL_FAILED, data


def card_json(card):
    expiry = f"{card.expiry_month}/{card.expiry_year[-2:]}" if card.expiry_month else ""
    return {"id": card.pk, "masked_pan": card.masked_pan, "expiry": expiry, "name": card.card_name,
            "balance": str(card.balance), "currency": card.currency.code, "status": card.status}


def _usd():
    return Currency.objects.filter(code="USD", is_active=True).first()


class CardsView(Base):
    def get(self, request):
        usd = _usd()
        cards = VirtualCard.objects.filter(user=request.user).select_related("currency").order_by("-created_at")
        return Response({
            "results": [card_json(c) for c in cards],
            "usd_balance": str(core.get_or_create_wallet(request.user, usd).balance) if usd else None,
        })

    @requires_pin
    @idempotent
    def post(self, request):
        usd = _usd()
        if not usd:
            return err("unavailable", "USD is not available on your account yet.", 503)
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Cards are not available right now.", 503)
        amount = core.parse_amount(request.data.get("initial_funding"))
        if amount is None or amount < Decimal("2.00"):
            return invalid({"initial_funding": "Minimum funding to create a card is $2.00."})

        txn, error = core._debit_wallet_for_bill(
            request.user, amount, usd, PheralTransaction.TransactionType.CARD_FUNDING,
            description="Virtual card creation", metadata={"purpose": "create_card"})
        if error:
            return err("insufficient_balance", error, 402)

        outcome, data = _flw_call("post", "/virtual-cards", json={
            "currency": "USD", "amount": float(amount),
            "billing_name": request.user.get_full_name() or request.user.username})

        if outcome == core.BILL_OK:
            card_data = data.get("data") or {}
            expiration = str(card_data.get("expiration", ""))
            try:
                card = VirtualCard.objects.create(
                    user=request.user, currency=usd, flw_card_id=str(card_data.get("id", "")),
                    masked_pan=card_data.get("masked_pan", ""),
                    expiry_month=expiration.split("/")[0] if expiration else "",
                    expiry_year=expiration.split("/")[-1] if expiration else "",
                    card_name=card_data.get("name_on_card", ""), balance=amount)
            except IntegrityError:
                # The issuer made the card but we couldn't save it. Keep the money held and shout.
                logger.critical("Card created at Flutterwave but not saved: txn %s", txn.reference)
                return Response({"status": "pending", "reference": txn.reference,
                                 "message": "We're still setting up your card. Your balance is on hold."}, status=202)
            core._complete_bill(txn, card.flw_card_id)
            return Response({"status": "completed", "card": card_json(card)}, status=201)
        if outcome == core.BILL_FAILED:
            core._refund_failed_bill(txn)
            return err("provider_declined", (data or {}).get("message") or "Could not create the card.")
        return Response({"status": "pending", "reference": txn.reference,
                         "message": "We're still confirming your card. Your balance is on hold."}, status=202)


class CardFreezeView(Base):
    throttle_classes = [MoneyThrottle]

    def post(self, request, pk):
        card = get_object_or_404(VirtualCard.objects.select_related("currency"), pk=pk, user=request.user)
        if card.status == VirtualCard.Status.TERMINATED:
            return err("terminated", "This card has been terminated.")
        freeze = card.status == VirtualCard.Status.ACTIVE
        outcome, data = _flw_call("put", f"/virtual-cards/{card.flw_card_id}/status/{'block' if freeze else 'unblock'}")
        if outcome == core.BILL_UNKNOWN:
            return err("provider_unreachable", "Could not reach the card issuer. Try again.", 502)
        if outcome == core.BILL_FAILED:
            return err("provider_declined", (data or {}).get("message") or "Could not update the card.")
        card.status = VirtualCard.Status.FROZEN if freeze else VirtualCard.Status.ACTIVE
        card.save(update_fields=["status"])
        return Response(card_json(card))


class CardFundView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request, pk):
        card = get_object_or_404(VirtualCard.objects.select_related("currency"), pk=pk, user=request.user,
                                 status=VirtualCard.Status.ACTIVE)
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None:
            return invalid({"amount": "Enter a valid amount."})
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, card.currency, PheralTransaction.TransactionType.CARD_FUNDING,
            description=f"Card funding - {card.masked_pan}", metadata={"purpose": "fund_card", "card_id": card.pk})
        if error:
            return err("insufficient_balance", error, 402)

        outcome, data = _flw_call("post", f"/virtual-cards/{card.flw_card_id}/fund",
                                  json={"amount": float(amount), "debit_currency": card.currency.code})
        if outcome == core.BILL_OK:
            VirtualCard.objects.filter(pk=card.pk).update(balance=F("balance") + amount)
            core._complete_bill(txn, str(card.flw_card_id))
            card.refresh_from_db()
            return Response({"status": "completed", "card": card_json(card)}, status=201)
        if outcome == core.BILL_FAILED:
            core._refund_failed_bill(txn)
            return err("provider_declined", (data or {}).get("message") or "Funding failed.")
        return Response({"status": "pending", "reference": txn.reference,
                         "message": "We're still confirming this top-up. Your balance is on hold."}, status=202)


class CardRevealView(Base):
    """Full number and CVV, fetched fresh every time. Never cached, stored or logged."""
    throttle_classes = [MoneyThrottle]

    def post(self, request, pk):
        card = get_object_or_404(VirtualCard, pk=pk, user=request.user)
        outcome, data = _flw_call("get", f"/virtual-cards/{card.flw_card_id}")
        if outcome != core.BILL_OK:
            return err("provider_unreachable", "Could not retrieve card details.", 502)
        body = data.get("data") or {}
        response = Response({"card_pan": body.get("card_pan", ""), "cvv": body.get("cvv", ""),
                             "expiration": body.get("expiration", "")})
        response["Cache-Control"] = "no-store"
        return response


# ============================================================
# VIRTUAL ACCOUNT
# ============================================================

class VirtualAccountView(Base):
    def get(self, request):
        a = VirtualAccount.objects.filter(user=request.user, is_active=True).first()
        if not a:
            return Response({"account": None})
        return Response({"account": {"account_number": a.account_number, "bank_name": a.bank_name,
                                     "account_name": a.account_name}})

    def post(self, request):
        """Permanent account number for topping up by bank transfer. Nigerian accounts need a BVN."""
        currency = core.get_default_currency(request.user)
        if not currency:
            return err("unavailable", "No wallet currency is configured.", 503)
        if VirtualAccount.objects.filter(user=request.user).exists():
            return err("exists", "You already have a virtual account.")
        bvn = str(request.data.get("bvn", "")).strip()
        if currency.code == "NGN" and not (bvn.isdigit() and len(bvn) == 11):
            return invalid({"bvn": "Enter your 11-digit BVN."})
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Not available right now.", 503)

        wallet_obj = core.get_or_create_wallet(request.user, currency)
        tx_ref = generate_reference(prefix="VA")
        outcome, data = _flw_call("post", "/virtual-account-numbers", json={
            "email": request.user.email or f"{request.user.username}@pheral.app", "is_permanent": True,
            "bvn": bvn, "tx_ref": tx_ref, "phonenumber": request.user.phone_number,
            "firstname": request.user.first_name, "lastname": request.user.last_name,
            "narration": f"Pheral - {core.virtual_account_display_name(request.user)}"})
        if outcome == core.BILL_UNKNOWN:
            return err("provider_unreachable", "Could not reach the payment network. Try again.", 502)
        if outcome == core.BILL_FAILED:
            return err("provider_declined", (data or {}).get("message") or "Could not create the account.")

        va = data.get("data") or {}
        number = va.get("account_number", "")
        if VirtualAccount.objects.filter(account_number=number).exists():
            return err("sandbox_duplicate", core._SANDBOX_VA_MESSAGE, 409)
        try:
            account = VirtualAccount.objects.create(
                user=request.user, wallet=wallet_obj, account_number=number, bank_name=va.get("bank_name", ""),
                account_name=va.get("account_name") or f"{request.user.first_name} {request.user.last_name}".strip(),
                flw_reference=va.get("flw_ref", tx_ref), order_ref=tx_ref)
        except IntegrityError:
            return err("sandbox_duplicate", core._SANDBOX_VA_MESSAGE, 409)
        return Response({"account": {"account_number": account.account_number, "bank_name": account.bank_name,
                                     "account_name": account.account_name}}, status=201)


# ============================================================
# STATUS (24-hour stories)
# ============================================================
#
# Unlike the old web pages (which show every status to every user), the app only shows a status to
# people who are MUTUAL contacts of the author: each of you has saved the other. Plus yourself.

STATUS_HOURS = 24
STATUS_MAX_MEDIA_MB = 25


def status_audience(user):
    """User ids whose statuses `user` may see (not including themselves): mutual contacts only.
    You must have saved them AND they must have saved you. Chatting or paying someone does not count."""
    saved_by_me = set(Contact.objects.filter(owner=user).values_list("contact_user_id", flat=True))
    saved_me = set(Contact.objects.filter(contact_user=user).values_list("owner_id", flat=True))
    ids = (saved_by_me & saved_me) - blocked_ids(user)
    ids.discard(user.pk)
    return ids


def status_json(st, seen=False, views=None, liked=False, likes=None):
    try:
        media = st.media.url if st.media else None
    except Exception:
        media = None
    data = {"id": st.pk, "type": st.status_type, "text": st.text, "media": media, "seen": seen,
            "created_at": st.created_at.isoformat(), "expires_at": st.expires_at.isoformat()}
    if views is not None:
        data["view_count"] = views
    if likes is not None:
        data["like_count"] = likes
    data["liked"] = liked
    return data


def visible_status_or_404(user, status_id):
    st = get_object_or_404(Status.objects.select_related("user"), pk=status_id, is_active=True,
                           expires_at__gt=timezone.now())
    if st.user_id != user.pk and st.user_id not in status_audience(user):
        raise Http404
    return st


class StatusesView(Base):
    """GET: my statuses + my circle's, grouped per person, unseen people first. POST: post a status."""
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        now = timezone.now()
        audience = status_audience(request.user)
        rows = list(Status.objects.filter(is_active=True, expires_at__gt=now,
                                          user_id__in=audience | {request.user.pk})
                    .select_related("user").order_by("created_at"))
        seen = set(StatusView.objects.filter(viewer=request.user, status__in=rows).values_list("status_id", flat=True))
        counts = dict(StatusView.objects.filter(status__in=[r for r in rows if r.user_id == request.user.pk])
                      .values("status_id").annotate(c=Count("pk"))
                      .values_list("status_id", "c"))
        liked = set(StatusLike.objects.filter(user=request.user, status__in=rows).values_list("status_id", flat=True))
        like_counts = dict(StatusLike.objects.filter(status__in=[r for r in rows if r.user_id == request.user.pk])
                           .values("status_id").annotate(c=Count("pk")).values_list("status_id", "c"))
        mine, groups = [], {}
        for r in rows:
            if r.user_id == request.user.pk:
                mine.append(status_json(r, True, counts.get(r.pk, 0), likes=like_counts.get(r.pk, 0)))
            else:
                groups.setdefault(r.user_id, {"user": user_brief(r.user), "items": []})["items"].append(
                    status_json(r, r.pk in seen, liked=r.pk in liked))
        others = []
        for g in groups.values():
            g["all_seen"] = all(i["seen"] for i in g["items"])
            g["latest_at"] = g["items"][-1]["created_at"]
            others.append(g)
        others.sort(key=lambda g: (g["all_seen"], _neg(g["latest_at"])))
        return Response({"mine": mine, "others": others})

    def post(self, request):
        text = str(request.data.get("text", "")).strip()[:1000]
        media = request.FILES.get("media")
        kind = Status.StatusType.TEXT
        if media:
            ctype = media.content_type or ""
            if media.size > STATUS_MAX_MEDIA_MB * 1024 * 1024:
                return err("too_large", f"Keep it under {STATUS_MAX_MEDIA_MB}MB.")
            if ctype.startswith("image/"):
                kind = Status.StatusType.IMAGE
            elif ctype.startswith("video/"):
                kind = Status.StatusType.VIDEO
            else:
                return err("invalid", "Only photos and videos can be posted.")
        if not text and not media:
            return invalid({"text": "Write something or add a photo or video."})
        st = Status.objects.create(user=request.user, status_type=kind, text=text, media=media,
                                   expires_at=timezone.now() + timedelta(hours=STATUS_HOURS))
        return Response(status_json(st, True, 0), status=201)


def _neg(iso):
    """Sort key: newer first."""
    return -datetime.fromisoformat(iso).timestamp()


class StatusDetailView(Base):
    def delete(self, request, pk):
        get_object_or_404(Status, pk=pk, user=request.user).delete()
        return Response(status=204)


class StatusSeenView(Base):
    """The app calls this when a status is shown on screen. Your own views don't count."""
    def post(self, request, pk):
        st = visible_status_or_404(request.user, pk)
        if st.user_id != request.user.pk:
            StatusView.objects.get_or_create(status=st, viewer=request.user)
        return Response(status=204)


class StatusViewersView(Base):
    def get(self, request, pk):
        st = get_object_or_404(Status, pk=pk, user=request.user, is_active=True)
        views = StatusView.objects.filter(status=st).select_related("viewer").order_by("-viewed_at")[:200]
        liked = set(StatusLike.objects.filter(status=st).values_list("user_id", flat=True))
        replied = set(StatusReplyLink.objects.filter(status=st).values_list("message__sender_id", flat=True))
        return Response({"results": [{**user_brief(v.viewer), "viewed_at": v.viewed_at.isoformat(),
                                      "liked": v.viewer_id in liked, "replied": v.viewer_id in replied} for v in views]})


class StatusLikeView(Base):
    """POST toggles my heart on a status (or pass {"liked": true/false}). The author gets one notification per person per status."""
    throttle_classes = [SyncThrottle]

    def post(self, request, pk):
        st = visible_status_or_404(request.user, pk)
        if st.user_id == request.user.pk:
            return err("self", "You can't like your own status.")
        want = request.data.get("liked")
        exists = StatusLike.objects.filter(status=st, user=request.user).exists()
        if want is None:
            want = not exists
        want = want in (True, "true", "True", "1", 1)
        if want and not exists:
            _, created = StatusLike.objects.get_or_create(status=st, user=request.user)
            StatusView.objects.get_or_create(status=st, viewer=request.user)
            tag = f"statuslike:{st.pk}:{request.user.pk}"
            # One heads-up per person per status, even if they like and unlike again.
            if created and not Notification.objects.filter(user=st.user, link=tag).exists():
                who = request.user.first_name or request.user.username
                what = (st.text[:60] or ("📷 Photo" if st.status_type == "image" else "🎥 Video" if st.status_type == "video" else "your status"))
                Notification.objects.create(user=st.user, notification_type=Notification.NotificationType.STATUS,
                                            title=f"❤️ {who} liked your status", body=what, link=tag)
        elif not want and exists:
            StatusLike.objects.filter(status=st, user=request.user).delete()
        return Response({"liked": want, "like_count": StatusLike.objects.filter(status=st).count()})


class StatusReplyView(Base):
    """A reply goes to the author as an ordinary direct message."""
    throttle_classes = [SyncThrottle]

    def post(self, request, pk):
        st = visible_status_or_404(request.user, pk)
        if st.user_id == request.user.pk:
            return err("self", "You can't reply to your own status.")
        text = str(request.data.get("text", "")).strip()[:2000]
        if not text:
            return invalid({"text": "Write something to send."})
        conversation = core.get_or_create_direct_conversation(request.user, st.user)
        message = Message.objects.create(conversation=conversation, sender=request.user,
                                         message_type=Message.MessageType.TEXT, content=text)
        try:
            media_url = st.media.url if st.media else ""
        except Exception:
            media_url = ""
        if st.status_type == Status.StatusType.IMAGE:
            preview, thumb = (st.text[:100] or "📷 Photo"), media_url
        elif st.status_type == Status.StatusType.VIDEO:
            preview, thumb = (st.text[:100] or "🎥 Video"), ""
        else:
            preview, thumb = st.text[:100], ""
        StatusReplyLink.objects.create(message=message, status=st, owner=st.user, kind=st.status_type,
                                       preview=preview, thumb=thumb[:500])
        StatusView.objects.get_or_create(status=st, viewer=request.user)
        Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
        core.push_message(message)
        return Response({"conversation_id": conversation.pk, "message": message_json(message, request.user)}, status=201)


# ============================================================
# ROUTES
# ============================================================


# ============================================================
# PAYMENT REQUESTS ("send me 2,500 for lunch")
# ============================================================

MAX_PENDING_REQUESTS = 20


def request_json(pr, user):
    return {"id": pr.pk, "status": pr.status, "amount": str(pr.amount), "currency": pr.currency.code,
            "symbol": pr.currency.symbol, "note": pr.note, "conversation_id": pr.conversation_id,
            "requester": user_brief(pr.requester), "payer": user_brief(pr.payer),
            "mine": pr.requester_id == user.pk, "created_at": pr.created_at.isoformat(),
            "reference": pr.transaction.reference if pr.transaction_id else None}


class RequestsView(Base):
    throttle_classes = [MoneyThrottle]

    def get(self, request):
        """?box=incoming (default, asked of me) or outgoing (I asked). Pending ones first."""
        key = "requester" if request.query_params.get("box") == "outgoing" else "payer"
        rows = (PaymentRequest.objects.filter(**{key: request.user}).select_related("requester", "payer", "currency", "transaction")
                .order_by("-pk")[:50])
        return Response({"results": [request_json(r, request.user) for r in rows]})

    def post(self, request):
        payer = User.objects.filter(username__iexact=str(request.data.get("username", "")).lstrip("@"), is_active=True).first()
        currency = Currency.objects.filter(code__iexact=str(request.data.get("currency", "")), is_active=True).first()
        amount = core.parse_amount(request.data.get("amount"))
        if amount is None or not payer or not currency:
            return err("invalid", "Check the amount, currency and username.")
        if payer.pk == request.user.pk:
            return err("self", "You can't request money from yourself.")
        mine, theirs = core.get_default_currency(request.user), core.get_default_currency(payer)
        if (mine and mine.pk != currency.pk) or (theirs and theirs.pk != currency.pk):
            return err("currency_mismatch", f"You can only request {mine.code if mine else 'your currency'} from people who also hold it. "
                                            f"{payer.display_name} holds {theirs.code if theirs else 'another currency'}.")
        if blocked_between(request.user, payer):
            return blocked_response()
        if PaymentRequest.objects.filter(requester=request.user, status=PaymentRequest.Status.PENDING).count() >= MAX_PENDING_REQUESTS:
            return err("too_many", "You have too many open requests. Wait for some to be paid or cancel them.", 429)
        note = str(request.data.get("note", "")).strip()[:255]
        conv = core.get_or_create_direct_conversation(request.user, payer)
        with transaction.atomic():
            pr = PaymentRequest.objects.create(requester=request.user, payer=payer, conversation=conv,
                                               amount=amount, currency=currency, note=note)
            msg = Message.objects.create(
                conversation=conv, sender=request.user, message_type=Message.MessageType.REQUEST,
                content=f"{currency.symbol}{amount:,.2f} requested" + (f" · {note}" if note else ""))
            pr.message = msg
            pr.save(update_fields=["message"])
            Conversation.objects.filter(pk=conv.pk).update(updated_at=timezone.now())
            core.push_message(msg)
        pr = PaymentRequest.objects.select_related("requester", "payer", "currency", "transaction").get(pk=pr.pk)
        return Response(request_json(pr, request.user), status=201)


class RequestDetailView(Base):
    def get(self, request, pk):
        pr = get_object_or_404(PaymentRequest.objects.select_related("requester", "payer", "currency", "transaction"),
                               Q(requester=request.user) | Q(payer=request.user), pk=pk)
        return Response(request_json(pr, request.user))


class RequestPayView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request, pk):
        pr = PaymentRequest.objects.select_related("requester", "payer", "currency").filter(pk=pk, payer=request.user).first()
        if not pr:
            return err("not_found", "Request not found.", 404)
        if pr.status != PaymentRequest.Status.PENDING:
            return err("not_pending", f"This request was already {pr.status}.", 409)
        if blocked_between(request.user, pr.requester):
            return blocked_response()
        over = check_daily_limit(request.user, pr.amount, pr.currency)
        if over:
            return over
        try:
            with transaction.atomic():
                locked = PaymentRequest.objects.select_for_update().get(pk=pr.pk)
                if locked.status != PaymentRequest.Status.PENDING:
                    return err("not_pending", f"This request was already {locked.status}.", 409)
                txn, _conv = core.send_wallet_payment(request.user, pr.requester, pr.currency, pr.amount,
                                                      pr.note or "Payment request")
                locked.status, locked.transaction, locked.responded_at = PaymentRequest.Status.PAID, txn, timezone.now()
                locked.save(update_fields=["status", "transaction", "responded_at"])
        except core.CurrencyMismatch:
            return err("currency_mismatch", f"This request is in {pr.currency.code}, which isn't your wallet's currency.")
        except core.InsufficientBalance:
            return err("insufficient_balance", "Insufficient Pocket balance.", 402)
        return Response({"reference": txn.reference, "status": "paid"}, status=201)


def _respond_request(request, pk, who, status):
    pr = PaymentRequest.objects.filter(pk=pk, **{who: request.user}).first()
    if not pr:
        return err("not_found", "Request not found.", 404)
    updated = PaymentRequest.objects.filter(pk=pr.pk, status=PaymentRequest.Status.PENDING).update(
        status=status, responded_at=timezone.now())
    if not updated:
        return err("not_pending", "This request was already answered.", 409)
    return Response({"status": status})


class RequestDeclineView(Base):
    def post(self, request, pk):
        return _respond_request(request, pk, "payer", PaymentRequest.Status.DECLINED)


class RequestCancelView(Base):
    def post(self, request, pk):
        return _respond_request(request, pk, "requester", PaymentRequest.Status.CANCELLED)


# ============================================================
# GROUP COLLECTIONS ("Excursion fee, 2,000 each, closes Friday")
# Money goes into the group's ledger exactly like a normal contribution; a collection only adds
# the target, deadline and the paid / pending list on top.
# ============================================================

def collection_open(col):
    return col.status == Collection.Status.OPEN and (col.deadline is None or col.deadline > timezone.now())


def collection_json(col, user):
    agg = col.payments.aggregate(total=Sum("amount"), people=Count("user", distinct=True))
    mine = col.payments.filter(user=user).aggregate(t=Sum("amount"))["t"]
    is_open = collection_open(col)
    return {"id": col.pk, "conversation_id": col.conversation_id, "title": col.title, "status": "open" if is_open else "closed",
            "amount_each": str(col.amount_each) if col.amount_each is not None else None,
            "target": str(col.target) if col.target is not None else None,
            "currency": col.currency.code, "symbol": col.currency.symbol,
            "deadline": col.deadline.isoformat() if col.deadline else None,
            "collected": str(agg["total"] or 0), "paid_count": agg["people"] or 0,
            "member_count": col.conversation.participants.count(),
            "my_paid": str(mine) if mine else None,
            "can_pay": is_open and not (col.amount_each is not None and mine),
            "creator": user_brief(col.creator)}


def _parse_deadline(request):
    raw = request.data.get("deadline")
    days = request.data.get("days")
    if raw:
        try:
            value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return (timezone.make_aware(value) if timezone.is_naive(value) else value), None
        except ValueError:
            return None, "Use a valid date for the deadline."
    if days:
        try:
            return timezone.now() + timedelta(days=min(max(int(days), 1), 365)), None
        except (TypeError, ValueError):
            return None, "Days must be a number."
    return None, None


class GroupCollectionsView(Base):
    throttle_classes = [MoneyThrottle]

    @group_guard
    def get(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk)
        rows = Collection.objects.filter(conversation=conversation).select_related("currency", "creator", "conversation").order_by("-pk")[:30]
        return Response({"results": [collection_json(c, request.user) for c in rows]})

    @group_guard
    def post(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        title = str(request.data.get("title", "")).strip()[:120]
        if not title:
            return invalid({"title": "Give the collection a name."})
        amount_each = target = None
        if request.data.get("amount_each") not in (None, ""):
            amount_each = core.parse_amount(request.data.get("amount_each"))
            if amount_each is None:
                return invalid({"amount_each": "Enter a valid amount."})
        if request.data.get("target") not in (None, ""):
            target = core.parse_amount(request.data.get("target"))
            if target is None:
                return invalid({"target": "Enter a valid target."})
        deadline, problem = _parse_deadline(request)
        if problem:
            return invalid({"deadline": problem})
        if deadline and deadline <= timezone.now():
            return invalid({"deadline": "The deadline must be in the future."})
        ledger = group_ops.ensure_ledger(conversation, request.user)
        if amount_each is not None and target is None:
            target = amount_each * conversation.participants.count()
        with transaction.atomic():
            col = Collection.objects.create(conversation=conversation, creator=request.user, title=title,
                                            amount_each=amount_each, target=target, currency=ledger.currency, deadline=deadline)
            msg = Message.objects.create(conversation=conversation, sender=request.user,
                                         message_type=Message.MessageType.COLLECTION, content=f"New collection: {title}")
            col.message = msg
            col.save(update_fields=["message"])
            Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
            core.push_message(msg)
        col = Collection.objects.select_related("currency", "creator", "conversation").get(pk=col.pk)
        return Response(collection_json(col, request.user), status=201)


def _collection_for(request, pk, admin=False):
    col = get_object_or_404(Collection.objects.select_related("currency", "creator", "conversation"), pk=pk)
    group_ops.get_group(request.user, col.conversation_id, admin=admin)       # raises GroupError for non-members
    return col


class CollectionDetailView(Base):
    """Totals for everyone; the paid list for every member; the pending list for admins only."""
    @group_guard
    def get(self, request, pk):
        col = _collection_for(request, pk)
        is_admin = group_ops.get_group(request.user, col.conversation_id)[1].is_admin
        paid_rows = (col.payments.values("user").annotate(total=Sum("amount"), last=Max("created_at")).order_by("-last"))
        users = User.objects.in_bulk([r["user"] for r in paid_rows])
        paid = [{**user_brief(users[r["user"]]), "amount": str(r["total"]), "at": r["last"].isoformat()}
                for r in paid_rows if r["user"] in users]
        data = {**collection_json(col, request.user), "paid": paid, "is_admin": is_admin}
        if is_admin:
            done = {r["user"] for r in paid_rows}
            data["pending"] = [user_brief(p.user) for p in
                               ConversationParticipant.objects.filter(conversation_id=col.conversation_id)
                               .exclude(user_id__in=done).select_related("user")[:300]]
        return Response(data)


class CollectionPayView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    @group_guard
    def post(self, request, pk):
        col = _collection_for(request, pk)
        if not collection_open(col):
            return err("closed", "This collection is closed.", 409)
        if col.amount_each is not None:
            amount = col.amount_each
            if col.payments.filter(user=request.user).exists():
                return err("already_paid", "You have already paid this one.", 409)
        else:
            amount = core.parse_amount(request.data.get("amount"))
            if amount is None:
                return invalid({"amount": "Enter a valid amount."})
        over = check_daily_limit(request.user, amount, col.currency)
        if over:
            return over
        if not cache.add(f"colpay:{col.pk}:{request.user.pk}", 1, 20):           # two taps, two keys: one payment
            return err("in_progress", "That payment is still being processed.", 409)
        try:
            txn, message, ledger = group_ops.contribute(request.user, col.conversation, amount)
            CollectionPayment.objects.create(collection=col, user=request.user, amount=amount, transaction=txn)
        finally:
            cache.delete(f"colpay:{col.pk}:{request.user.pk}")
        return Response({"reference": txn.reference, "collection": collection_json(col, request.user)}, status=201)


class CollectionRemindView(Base):
    """Nudges everyone who hasn't paid. Once every 6 hours per collection."""
    throttle_classes = [MoneyThrottle]

    @group_guard
    def post(self, request, pk):
        col = _collection_for(request, pk, admin=True)
        if not collection_open(col):
            return err("closed", "This collection is closed.", 409)
        if col.last_reminded_at and timezone.now() - col.last_reminded_at < timedelta(hours=6):
            return err("too_soon", "You reminded everyone recently. Try again later.", 429)
        done = set(col.payments.values_list("user_id", flat=True))
        pending = list(ConversationParticipant.objects.filter(conversation_id=col.conversation_id)
                       .exclude(user_id__in=done).exclude(user=request.user).values_list("user_id", flat=True)[:300])
        due = f"{col.currency.symbol}{col.amount_each:,.0f} " if col.amount_each is not None else ""
        for uid in pending:
            Notification.objects.create(user_id=uid, notification_type=Notification.NotificationType.GROUP,
                                        title=f"Reminder: {col.title}", body=f"{due}is due in {col.conversation.name or 'your group'}.",
                                        link=f"/chat/{col.conversation_id}")
        col.last_reminded_at = timezone.now()
        col.save(update_fields=["last_reminded_at"])
        return Response({"reminded": len(pending)})


class CollectionCloseView(Base):
    @group_guard
    def post(self, request, pk):
        col = _collection_for(request, pk, admin=True)
        if col.status != Collection.Status.CLOSED:
            col.status = Collection.Status.CLOSED
            col.save(update_fields=["status"])
            group_ops.system_message(col.conversation, request.user, f"Collection closed: {col.title}")
        return Response({"status": "closed"})


class FloatReportView(Base):
    """Staff only. What Pheral owes users, what Pheral has earned, and what is free to take out."""

    def get(self, request):
        if not request.user.is_staff:
            return err("forbidden", "Staff only.", 403)
        from .models import Currency, Wallet, company_user
        owner = company_user()
        pct = Decimal(str(getattr(settings, "FLOAT_RESERVE_PERCENT", "30")))
        rows = []
        for c in Currency.objects.filter(is_active=True):
            wallets = Wallet.objects.filter(currency=c)
            users_total = wallets.exclude(user=owner).aggregate(t=Sum("balance"))["t"] or Decimal("0.00")
            company = wallets.filter(user=owner).aggregate(t=Sum("balance"))["t"] or Decimal("0.00") if owner else Decimal("0.00")
            if users_total == 0 and company == 0:
                continue
            reserve = (users_total * pct / Decimal("100")).quantize(Decimal("0.01"))
            rows.append({"currency": c.code, "owed_to_users": str(users_total), "company_balance": str(company),
                         "reserve_required": str(reserve), "should_hold_at_provider": str(users_total + company)})
        provider = None
        try:
            if settings.FLW_SECRET_KEY:
                r = requests.get("https://api.flutterwave.com/v3/balances/NGN",
                                 headers={"Authorization": f"Bearer {settings.FLW_SECRET_KEY}"}, timeout=15)
                provider = (r.json().get("data") or {}).get("available_balance")
        except Exception:
            provider = None
        ngn = next((x for x in rows if x["currency"] == "NGN"), None)
        drift = None
        if provider is not None and ngn:
            drift = str((Decimal(str(provider)) - Decimal(ngn["should_hold_at_provider"])).quantize(Decimal("0.01")))
        return Response({"reserve_percent": str(pct), "company_account": owner.username if owner else None,
                         "currencies": rows, "flutterwave_ngn_balance": provider,
                         "ngn_drift": drift,
                         "note": "drift = provider balance minus (owed to users + company wallet). Negative means a shortfall."})


urlpatterns = [
    # groups
    path("groups/", GroupsView.as_view()),
    path("groups/<int:pk>/", GroupDetailView.as_view()),
    path("groups/<int:pk>/members/", GroupMembersView.as_view()),
    path("groups/<int:pk>/invite/", GroupInviteView.as_view()),
    path("groups/join/", GroupJoinView.as_view()),
    path("groups/invite/<str:code>/", GroupInvitePreviewView.as_view()),
    path("groups/<int:pk>/members/<str:username>/", GroupMemberDetailView.as_view()),
    path("groups/<int:pk>/members/<str:username>/admin/", GroupAdminToggleView.as_view()),
    path("groups/<int:pk>/leave/", GroupLeaveView.as_view()),
    path("groups/<int:pk>/contribute/", GroupContributeView.as_view()),
    path("groups/<int:pk>/withdraw/", GroupWithdrawView.as_view()),
    path("groups/<int:pk>/ledger/", GroupLedgerView.as_view()),
    path("groups/<int:pk>/collections/", GroupCollectionsView.as_view()),
    path("collections/<int:pk>/", CollectionDetailView.as_view()),
    path("collections/<int:pk>/pay/", CollectionPayView.as_view()),
    path("collections/<int:pk>/remind/", CollectionRemindView.as_view()),
    path("collections/<int:pk>/close/", CollectionCloseView.as_view()),

    # payment requests
    path("requests/", RequestsView.as_view()),
    path("requests/<int:pk>/", RequestDetailView.as_view()),
    path("requests/<int:pk>/pay/", RequestPayView.as_view()),
    path("requests/<int:pk>/decline/", RequestDeclineView.as_view()),
    path("requests/<int:pk>/cancel/", RequestCancelView.as_view()),
    # status
    path("statuses/", StatusesView.as_view()),
    path("statuses/<int:pk>/", StatusDetailView.as_view()),
    path("statuses/<int:pk>/seen/", StatusSeenView.as_view()),
    path("statuses/<int:pk>/viewers/", StatusViewersView.as_view()),
    path("statuses/<int:pk>/reply/", StatusReplyView.as_view()),
    path("statuses/<int:pk>/like/", StatusLikeView.as_view()),
    # contacts / presence
    path("contacts/sync/", ContactsSyncView.as_view()),
    path("contacts/phone/", SavedPhoneContactsView.as_view()),
    path("presence/", PresenceView.as_view()),
    # wallet extras
    path("fx/quote/", FxQuoteView.as_view()),
    path("fx/convert/", FxConvertView.as_view()),
    path("receipts/<str:reference>/", ReceiptView.as_view()),
    path("bank-accounts/", BankAccountsView.as_view()),
    path("bank-accounts/<int:pk>/", BankAccountDetailView.as_view()),
    path("withdrawals/<str:reference>/sync/", WithdrawalSyncView.as_view()),
    # bills
    path("bills/networks/", NetworksView.as_view()),
    path("bills/networks/<int:pk>/data-plans/", DataPlansView.as_view()),
    path("bills/airtime/", AirtimeView.as_view()),
    path("bills/data/", DataBundleView.as_view()),
    path("bills/<str:reference>/sync/", BillSyncView.as_view()),
    # cards / virtual account
    path("admin/float/", FloatReportView.as_view()),
    path("cards/", CardsView.as_view()),
    path("cards/<int:pk>/freeze/", CardFreezeView.as_view()),
    path("cards/<int:pk>/fund/", CardFundView.as_view()),
    path("cards/<int:pk>/reveal/", CardRevealView.as_view()),
    path("virtual-account/", VirtualAccountView.as_view()),
]