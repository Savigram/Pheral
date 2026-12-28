"""
Group payments as plain functions (no request/response), used by api_more.py.

Same rules as the web views (group_contribute / group_withdraw), with two fixes:
  * lock order is ALWAYS ledger -> wallet, so two requests can never deadlock
  * the payment message is pushed with on_commit, so nobody sees a payment that rolled back
"""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from . import views as core
from .models import (
    Conversation, ConversationParticipant, GroupLedger, GroupLedgerEntry, LedgerEntry,
    Message, PheralTransaction, RevenueRecord, Wallet, WithdrawalApproval, WithdrawalRequest,
)


class GroupError(Exception):
    def __init__(self, code, message, http=400):
        super().__init__(message)
        self.code, self.message, self.http = code, message, http


def get_group(user, conversation_id, admin=False):
    """The group, the caller's participant row, or GroupError. Never leaks other people's groups."""
    conversation = Conversation.objects.filter(
        pk=conversation_id, conversation_type=Conversation.ConversationType.GROUP, is_active=True,
    ).first()
    participant = (ConversationParticipant.objects.filter(conversation=conversation, user=user).first()
                   if conversation else None)
    if participant is None:
        raise GroupError("not_found", "Group not found.", 404)
    if admin and not participant.is_admin:
        raise GroupError("forbidden", "Only group admins can do that.", 403)
    return conversation, participant


def ensure_ledger(conversation, user):
    ledger = GroupLedger.objects.select_related("currency").filter(conversation=conversation).first()
    if ledger is None:
        currency = core.get_default_currency(user)
        if currency is None:
            raise GroupError("no_currency", "No wallet currency is configured.", 503)
        ledger, _ = GroupLedger.objects.get_or_create(conversation=conversation, defaults={"currency": currency})
        ledger = GroupLedger.objects.select_related("currency").get(pk=ledger.pk)
    return ledger


def system_message(conversation, actor, text):
    message = Message.objects.create(
        conversation=conversation, sender=actor, message_type=Message.MessageType.SYSTEM, content=text,
    )
    Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
    core.push_message(message)
    return message


def contribute(user, conversation, amount):
    """Personal wallet -> group balance. The member pays a small fee on top; the group gets the full amount.
    Returns (txn, message, ledger)."""
    ledger = ensure_ledger(conversation, user)
    wallet_obj = core.get_or_create_wallet(user, ledger.currency)
    fee = core.get_group_fee(amount, ledger.currency)
    total = amount + fee

    with transaction.atomic():
        locked_ledger = GroupLedger.objects.select_for_update().select_related("currency").get(pk=ledger.pk)
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_wallet.balance < total:
            raise GroupError("insufficient_balance",
                             "Insufficient wallet balance." if fee <= 0 else
                             f"Insufficient wallet balance. You need {locked_ledger.currency.symbol}{total:,.2f} "
                             f"({locked_ledger.currency.symbol}{amount:,.2f} + {locked_ledger.currency.symbol}{fee:,.2f} fee).", 402)

        before = locked_wallet.balance
        locked_wallet.balance -= total
        locked_wallet.save(update_fields=["balance", "updated_at"])
        locked_ledger.balance += amount
        locked_ledger.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.GROUP_TRANSFER,
            amount=amount, fee=fee, currency=locked_ledger.currency,
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description=f"Contribution to {conversation.name or 'group'}",
        )
        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet, entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=before, balance_after=before - amount, description="Group contribution",
        )
        if fee > 0:
            LedgerEntry.objects.create(
                transaction=txn, wallet=locked_wallet, entry_type=LedgerEntry.EntryType.DEBIT, amount=fee,
                balance_before=before - amount, balance_after=locked_wallet.balance, description="Group payment fee",
            )
            RevenueRecord.objects.create(
                user=user, revenue_type=RevenueRecord.RevenueType.PAYMENT_FEE, amount=fee, currency=locked_ledger.currency,
                transaction=txn, description="Group payment fee")
        GroupLedgerEntry.objects.create(
            ledger=locked_ledger, user=user, entry_type=GroupLedgerEntry.EntryType.CONTRIBUTION,
            amount=amount, description=f"@{user.username} contributed",
        )
        message = Message.objects.create(
            conversation=conversation, sender=user, message_type=Message.MessageType.PAYMENT,
            content=f"{locked_ledger.currency.symbol}{amount:,.2f} contributed to the group", transaction=txn,
        )
        Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
        core.push_message(message)

    return txn, message, locked_ledger


def withdraw(user, conversation, amount, approved=False):
    """Group balance -> admin's wallet, minus the group's fee. Caller must already be an admin.
    A group that needs more than one approval only pays through approve_withdrawal (approved=True)."""
    ledger = ensure_ledger(conversation, user)
    if ledger.approvals_required > 1 and not approved:
        raise GroupError("needs_approval", "This group needs more than one admin to approve withdrawals.", 409)
    wallet_obj = core.get_or_create_wallet(user, ledger.currency)

    with transaction.atomic():
        locked_ledger = GroupLedger.objects.select_for_update().select_related("currency").get(pk=ledger.pk)
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_ledger.balance < amount:
            raise GroupError("insufficient_balance", "Insufficient group balance.", 402)

        fee = min(locked_ledger.withdrawal_fee, amount)
        net = amount - fee

        locked_ledger.balance -= amount
        locked_ledger.save(update_fields=["balance", "updated_at"])

        before = locked_wallet.balance
        locked_wallet.balance += net
        locked_wallet.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            recipient=user, recipient_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.GROUP_TRANSFER,
            amount=max(net, Decimal("0.01")), fee=fee, currency=locked_ledger.currency,
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description=f"Withdrawal from {conversation.name or 'group'}",
        )
        if net > 0:
            LedgerEntry.objects.create(
                transaction=txn, wallet=locked_wallet, entry_type=LedgerEntry.EntryType.CREDIT, amount=net,
                balance_before=before, balance_after=locked_wallet.balance, description="Group withdrawal",
            )
        GroupLedgerEntry.objects.create(
            ledger=locked_ledger, user=user, entry_type=GroupLedgerEntry.EntryType.WITHDRAWAL,
            amount=amount, description=f"@{user.username} withdrew",
        )
        if fee > 0:
            GroupLedgerEntry.objects.create(
                ledger=locked_ledger, user=user, entry_type=GroupLedgerEntry.EntryType.FEE,
                amount=fee, description="Withdrawal fee",
            )
        message = Message.objects.create(
            conversation=conversation, sender=user, message_type=Message.MessageType.PAYMENT,
            content=f"{locked_ledger.currency.symbol}{net:,.2f} withdrawn from the group", transaction=txn,
        )
        Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
        core.push_message(message)

    return txn, message, locked_ledger

# ============================================================
# WITHDRAWALS THAT NEED MORE THAN ONE ADMIN
# The money only moves in approve_withdrawal, when enough different admins have agreed.
# ============================================================

def admin_ids(conversation):
    return set(ConversationParticipant.objects.filter(conversation=conversation, is_admin=True)
               .values_list("user_id", flat=True))


def _money(symbol, amount):
    return f"{symbol}{amount:,.2f}".replace(".00", "")


def valid_approvals(req):
    """Approvals that count: only from people who are still admins right now."""
    return req.approvals.filter(user_id__in=admin_ids(req.conversation)).values("user").distinct().count()


def request_withdrawal(user, conversation, amount, note=""):
    """An admin asks to withdraw. Their own PIN already passed; they count as the first approval."""
    ledger = ensure_ledger(conversation, user)
    required = ledger.approvals_required
    admins = len(admin_ids(conversation))
    if admins < required:
        raise GroupError("not_enough_admins",
                         f"This group needs {required} admins to approve withdrawals but has {admins}. Add another admin first.", 409)
    with transaction.atomic():
        locked = GroupLedger.objects.select_for_update().select_related("currency").get(pk=ledger.pk)
        waiting = sum((r.amount for r in WithdrawalRequest.objects.filter(
            conversation=conversation, status=WithdrawalRequest.Status.PENDING)), Decimal("0.00"))
        if locked.balance < amount + waiting:
            raise GroupError("insufficient_balance",
                             "The group balance can't cover this on top of the requests already waiting.", 402)
        req = WithdrawalRequest.objects.create(conversation=conversation, requester=user, amount=amount,
                                               note=(note or "")[:140], required=locked.approvals_required)
        WithdrawalApproval.objects.create(request=req, user=user)
        message = Message.objects.create(
            conversation=conversation, sender=user, message_type=Message.MessageType.WITHDRAWAL,
            content=f"Withdrawal request: {_money(locked.currency.symbol, amount)}")
        req.message = message
        req.save(update_fields=["message"])
        Conversation.objects.filter(pk=conversation.pk).update(updated_at=timezone.now())
        core.push_message(message)
    return req


def approve_withdrawal(user, request_id):
    """One more admin agrees. When enough different admins have, the money moves. Returns the request."""
    with transaction.atomic():
        req = (WithdrawalRequest.objects.select_for_update().select_related("conversation", "requester")
               .filter(pk=request_id).first())
        if req is None:
            raise GroupError("not_found", "Request not found.", 404)
        conversation, _ = get_group(user, req.conversation_id, admin=True)
        if req.status != WithdrawalRequest.Status.PENDING:
            raise GroupError("closed", f"This request is already {req.get_status_display().lower()}.", 409)
        admins = admin_ids(conversation)
        if req.requester_id not in admins:
            _finish(req, user, WithdrawalRequest.Status.DECLINED)
            system_message(conversation, user, f"Withdrawal request closed: @{req.requester.username} is no longer an admin")
            return req                                  # returned, not raised: raising would roll back the closing above
        if req.approvals.filter(user=user).exists():
            raise GroupError("already_approved", "You have already approved this one. Another admin has to approve it.", 409)
        WithdrawalApproval.objects.create(request=req, user=user)
        count = valid_approvals(req)
        symbol = conversation.group_ledger.currency.symbol
        if count < req.required:
            system_message(conversation, user, f"@{user.username} approved the withdrawal ({count} of {req.required})")
            return req
        try:
            txn, _message, _ledger = withdraw(req.requester, conversation, req.amount, approved=True)
        except GroupError as exc:
            _finish(req, user, WithdrawalRequest.Status.FAILED)
            system_message(conversation, user, f"Withdrawal could not be paid: {exc.message}")
            return req
        req.reference = txn.reference
        _finish(req, user, WithdrawalRequest.Status.PAID)
        system_message(conversation, user,
                       f"@{user.username} approved. {_money(symbol, req.amount)} went to @{req.requester.username} ({count} of {req.required} approvals)")
    return req


def decline_withdrawal(user, request_id):
    """Any admin can decline a waiting request (the one who asked can withdraw it the same way)."""
    with transaction.atomic():
        req = (WithdrawalRequest.objects.select_for_update().select_related("conversation", "requester")
               .filter(pk=request_id).first())
        if req is None:
            raise GroupError("not_found", "Request not found.", 404)
        conversation, _ = get_group(user, req.conversation_id, admin=True)
        if req.status != WithdrawalRequest.Status.PENDING:
            raise GroupError("closed", f"This request is already {req.get_status_display().lower()}.", 409)
        _finish(req, user, WithdrawalRequest.Status.DECLINED)
        symbol = conversation.group_ledger.currency.symbol
        who = "withdrew their request" if user.pk == req.requester_id else f"declined @{req.requester.username}'s request"
        system_message(conversation, user, f"@{user.username} {who} for {_money(symbol, req.amount)}")
    return req


def _finish(req, user, status):
    req.status = status
    req.decided_by = user
    req.decided_at = timezone.now()
    req.save(update_fields=["status", "decided_by", "decided_at", "reference"])
