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
    Message, PheralTransaction, RevenueRecord, Wallet,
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


def withdraw(user, conversation, amount):
    """Group balance -> admin's wallet, minus the group's fee. Caller must already be an admin."""
    ledger = ensure_ledger(conversation, user)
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