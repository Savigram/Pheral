"""
Class groups: withdrawals that need more than one admin, and polls. Mounted at /api/v1/ (see config/urls.py).

The class label itself (school, department, level, session) lives on Conversation and is read and written
through the normal group endpoints in api_more.py. The rules for who may approve and when money moves are in
group_ops.py (request_withdrawal / approve_withdrawal / decline_withdrawal); these views only translate.
Pheral is a messaging app, not a bank. Payments in Pocket are processed by Flutterwave.
"""
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from . import group_ops
from . import views as core
from .api import Base, MoneyThrottle, err, idempotent, invalid, message_json, user_brief
from .api_more import _parse_deadline, group_guard
from .models import (
    Conversation, ConversationParticipant, Message, Poll, PollOption, PollVote, WithdrawalRequest,
)
from .pin_core import requires_pin

MAX_APPROVALS = 3
MAX_POLL_OPTIONS = 8


# ============================================================
# WITHDRAWAL SETTINGS AND REQUESTS
# ============================================================

def withdrawal_json(req, user):
    conv = req.conversation
    ledger = conv.group_ledger
    admins = group_ops.admin_ids(conv)
    approvals = list(req.approvals.select_related("user").order_by("created_at"))
    valid = [a for a in approvals if a.user_id in admins]
    mine = any(a.user_id == user.pk for a in approvals)
    pending = req.status == WithdrawalRequest.Status.PENDING
    return {
        "id": req.pk, "conversation_id": req.conversation_id, "status": req.status,
        "amount": str(req.amount), "symbol": ledger.currency.symbol, "currency": ledger.currency.code,
        "note": req.note, "required": req.required, "requester": user_brief(req.requester),
        "approved": [user_brief(a.user) for a in valid], "approved_count": len(valid),
        "can_approve": pending and user.pk in admins and not mine,
        "can_decline": pending and user.pk in admins,
        "created_at": req.created_at.isoformat(),
    }


class WalletSettingsView(Base):
    """Admins choose how many different admins must agree before money leaves the group balance."""
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @requires_pin
    @group_guard
    def patch(self, request, pk):
        conversation, _ = group_ops.get_group(request.user, pk, admin=True)
        try:
            wanted = int(request.data.get("approvals_required"))
        except (TypeError, ValueError):
            return invalid({"approvals_required": "Pick 1, 2 or 3."})
        if wanted < 1 or wanted > MAX_APPROVALS:
            return invalid({"approvals_required": "Pick 1, 2 or 3."})
        admins = len(group_ops.admin_ids(conversation))
        if wanted > admins:
            return err("not_enough_admins", f"You need at least {wanted} admins first. This group has {admins}.", 409)
        ledger = group_ops.ensure_ledger(conversation, request.user)
        if ledger.approvals_required != wanted:
            old = ledger.approvals_required
            ledger.approvals_required = wanted
            ledger.save(update_fields=["approvals_required", "updated_at"])
            # Said in the chat so every member sees it, including when it is lowered.
            group_ops.system_message(
                conversation, request.user,
                f"@{request.user.username} changed withdrawals from {old} to {wanted} admin approval{'s' if wanted != 1 else ''}")
        return Response({"approvals_required": ledger.approvals_required, "admins": admins})


def _req(pk):
    return get_object_or_404(WithdrawalRequest.objects.select_related("conversation", "requester"), pk=pk)


class WithdrawalDetailView(Base):
    @group_guard
    def get(self, request, pk):
        req = _req(pk)
        group_ops.get_group(request.user, req.conversation_id)
        return Response(withdrawal_json(req, request.user))


class WithdrawalApproveView(Base):
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    @group_guard
    def post(self, request, pk):
        req = group_ops.approve_withdrawal(request.user, pk)
        req = _req(req.pk)
        return Response(withdrawal_json(req, request.user))


class WithdrawalDeclineView(Base):
    @group_guard
    def post(self, request, pk):
        req = group_ops.decline_withdrawal(request.user, pk)
        return Response(withdrawal_json(_req(req.pk), request.user))


# ============================================================
# POLLS
# ============================================================

def poll_json(poll, user, is_admin):
    now = timezone.now()
    closed = poll.is_closed or (poll.closes_at is not None and poll.closes_at <= now)
    counts = dict(poll.votes.values_list("option_id").annotate(c=Count("id")))
    mine = set(poll.votes.filter(user=user).values_list("option_id", flat=True))
    data = {
        "id": poll.pk, "conversation_id": poll.conversation_id, "question": poll.question, "multiple": poll.multiple,
        "closed": closed, "closes_at": poll.closes_at.isoformat() if poll.closes_at else None,
        "voters": poll.votes.values("user").distinct().count(),
        "member_count": ConversationParticipant.objects.filter(conversation_id=poll.conversation_id).count(),
        "creator": user_brief(poll.creator), "is_admin": is_admin,
        "can_close": (is_admin or poll.creator_id == user.pk) and not closed,
        "my_votes": sorted(mine),
        "options": [{"id": o.pk, "text": o.text, "votes": counts.get(o.pk, 0)} for o in poll.options.all()],
    }
    if is_admin:                       # who voted what is for admins only; members see counts
        who = {}
        for v in poll.votes.select_related("user").order_by("created_at")[:1500]:
            who.setdefault(v.option_id, []).append(user_brief(v.user))
        for o in data["options"]:
            o["voters_list"] = who.get(o["id"], [])
    return data


def _poll_for(request, pk):
    poll = get_object_or_404(Poll.objects.select_related("conversation", "creator"), pk=pk)
    _, participant = group_ops.get_group(request.user, poll.conversation_id)
    return poll, participant


class GroupPollsView(Base):
    @group_guard
    def get(self, request, pk):
        conversation, participant = group_ops.get_group(request.user, pk)
        rows = Poll.objects.filter(conversation=conversation).select_related("creator").order_by("-pk")[:30]
        return Response({"results": [poll_json(p, request.user, participant.is_admin) for p in rows]})

    @group_guard
    def post(self, request, pk):
        conversation, participant = group_ops.get_group(request.user, pk)
        if conversation.only_admins_post and not participant.is_admin:
            return err("admins_only", "Only admins can post in this group.", 403)
        question = str(request.data.get("question", "")).strip()[:200]
        if not question:
            return invalid({"question": "Ask a question."})
        raw = request.data.get("options")
        if not isinstance(raw, list):
            return invalid({"options": "Add at least two options."})
        options = []
        for item in raw:
            text = str(item).strip()[:100]
            if text and text.lower() not in [o.lower() for o in options]:
                options.append(text)
        if len(options) < 2:
            return invalid({"options": "Add at least two different options."})
        if len(options) > MAX_POLL_OPTIONS:
            return invalid({"options": f"A poll can have at most {MAX_POLL_OPTIONS} options."})
        closes_at, problem = _parse_deadline(request)
        if problem:
            return invalid({"closes_at": problem})
        if closes_at and closes_at <= timezone.now():
            return invalid({"closes_at": "The closing time must be in the future."})
        multiple = request.data.get("multiple") in (True, "true", "True", 1, "1")
        with transaction.atomic():
            poll = Poll.objects.create(conversation=conversation, creator=request.user, question=question,
                                       multiple=multiple, closes_at=closes_at)
            PollOption.objects.bulk_create([PollOption(poll=poll, text=t, position=i) for i, t in enumerate(options)])
            msg = Message.objects.create(conversation=conversation, sender=request.user,
                                         message_type=Message.MessageType.POLL, content=f"Poll: {question}")
            poll.message = msg
            poll.save(update_fields=["message"])
            Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
            core.push_message(msg)
        poll = Poll.objects.select_related("creator").get(pk=poll.pk)
        return Response({**poll_json(poll, request.user, participant.is_admin), "message": message_json(msg, request.user)},
                        status=201)


class PollDetailView(Base):
    @group_guard
    def get(self, request, pk):
        poll, participant = _poll_for(request, pk)
        return Response(poll_json(poll, request.user, participant.is_admin))


class PollVoteView(Base):
    """Sets MY votes to exactly the options sent (an empty list takes my vote back)."""

    @group_guard
    def post(self, request, pk):
        poll, participant = _poll_for(request, pk)
        if poll.is_closed or (poll.closes_at is not None and poll.closes_at <= timezone.now()):
            return err("closed", "This poll is closed.", 409)
        ids = request.data.get("options")
        if not isinstance(ids, list):
            return invalid({"options": "Pick an option."})
        try:
            ids = list(dict.fromkeys(int(i) for i in ids))
        except (TypeError, ValueError):
            return invalid({"options": "Pick an option."})
        if len(ids) > 1 and not poll.multiple:
            return invalid({"options": "Pick one option."})
        valid = set(poll.options.values_list("pk", flat=True))
        if any(i not in valid for i in ids):
            return invalid({"options": "That option isn't in this poll."})
        with transaction.atomic():
            PollVote.objects.filter(poll=poll, user=request.user).delete()
            PollVote.objects.bulk_create([PollVote(poll=poll, option_id=i, user=request.user) for i in ids])
        return Response(poll_json(poll, request.user, participant.is_admin))


class PollCloseView(Base):
    @group_guard
    def post(self, request, pk):
        poll, participant = _poll_for(request, pk)
        if not (participant.is_admin or poll.creator_id == request.user.pk):
            return err("forbidden", "Only the person who asked, or an admin, can close this poll.", 403)
        if not poll.is_closed:
            poll.is_closed = True
            poll.save(update_fields=["is_closed"])
            group_ops.system_message(poll.conversation, request.user, f"Poll closed: {poll.question}")
        return Response(poll_json(poll, request.user, participant.is_admin))


urlpatterns = [
    path("groups/<int:pk>/wallet-settings/", WalletSettingsView.as_view()),
    path("withdrawals/<int:pk>/", WithdrawalDetailView.as_view()),
    path("withdrawals/<int:pk>/approve/", WithdrawalApproveView.as_view()),
    path("withdrawals/<int:pk>/decline/", WithdrawalDeclineView.as_view()),
    path("groups/<int:pk>/polls/", GroupPollsView.as_view()),
    path("polls/<int:pk>/", PollDetailView.as_view()),
    path("polls/<int:pk>/vote/", PollVoteView.as_view()),
    path("polls/<int:pk>/close/", PollCloseView.as_view()),
]
