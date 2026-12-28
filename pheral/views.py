"""
Pheral views.

Every view / helper is defined exactly once.
Money movement rules used throughout:
  * every balance change happens inside transaction.atomic() with select_for_update()
  * every balance change writes a LedgerEntry
  * external providers (Flutterwave) are only called AFTER our own debit is safely
    recorded as PENDING, and a refund only happens when the provider gave a
    definite "no". A timeout / 5xx leaves the transaction PENDING for the webhook
    or the sync endpoint to settle.
Live chat: every Message that should reach an open chat goes through push_message(),
which broadcasts over Django Channels once the DB transaction has committed.
"""
import base64
import hashlib
import hmac
import json
import logging
import threading
import re
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

import phonenumbers
import requests
from babel import Locale
from babel.numbers import (
    get_currency_name,
    get_currency_precision,
    get_currency_symbol,
    get_territory_currencies,
)
from phonenumbers import NumberParseException, PhoneNumberFormat

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Prefetch, Q, Value, When
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .consumers import broadcast_job_event, broadcast_message, broadcast_read, notify_user, serialize_job
from .geo import CITY_SUGGESTIONS, STATE_CHOICES, guess_state, normalize_state, state_label
from .guards import room_in_pocket
from .sms import send_otp_sms
from .models import (
    AgentActivity,
    AgentCommand,
    BankAccount,
    Contact,
    Conversation,
    ConversationParticipant,
    Currency,
    ExchangeRate,
    GroupLedger,
    GroupLedgerEntry,
    HireJob,
    HirePayment,
    HireRequest,
    LedgerEntry,
    Message,
    MessageRead,
    NetworkProvider,
    Notification,
    PheralTransaction,
    PhoneOTP,
    Post,
    PostComment,
    PostLike,
    PushDevice,
    Receipt,
    RevenueRecord,
    Status,
    StatusView,
    User,
    UserPresence,
    VirtualAccount,
    VirtualCard,
    Wallet,
    WalletToken,
    generate_reference,
)

logger = logging.getLogger("pheral")

FLW_API = "https://api.flutterwave.com/v3"

# The page sends a heartbeat every 60s, so "online" = seen within 2.5 minutes.
PRESENCE_ONLINE_WINDOW = timedelta(seconds=150)


# ============================================================
# LIVE CHAT PUSH
# ============================================================

def run_in_background(fn, *args):
    """
    Runs slow follow-up work (socket broadcast, Firebase push) after the response is already on its way,
    so the sender's phone gets its answer straight away. Errors are logged, never raised to the sender.
    """
    def runner():
        try:
            fn(*args)
        except Exception:
            logging.getLogger(__name__).exception("background task %s failed", getattr(fn, "__name__", "?"))
        finally:
            from django.db import connection
            connection.close()
    threading.Thread(target=runner, daemon=True).start()


def push_message(message):
    """
    Broadcast a saved Message to everyone with that chat open. Deferred with
    on_commit so a client never receives a message whose row isn't visible yet,
    or one from a payment that later rolled back. Outside a transaction it runs now.
    """
    def go():
        # Read what is needed now, on this request's own database connection; a background thread would
        # first have to open a new one, which delays the other person's phone.
        try:
            from .consumers import prepare_broadcast, send_prepared
            prepared = prepare_broadcast(message)
        except Exception:
            logging.getLogger(__name__).exception("prepare_broadcast failed")
            run_in_background(broadcast_message, message)
            return
        # Sent right here, not from a new thread. A plain thread has no running event loop, so every
        # group_send there opens a fresh Redis connection (slow, and it is what made messages land late
        # in the other person's open chat). Here the send reuses the server's already-open connection and
        # takes a few milliseconds; the sender's answer is not held up by anything slow.
        send_prepared(*prepared)

    transaction.on_commit(go)


# ============================================================
# PHONE / REGION HELPERS
# ============================================================

DEFAULT_REGION = "NG"

_territory_names = Locale("en").territories

# Every country phonenumbers can validate, with its English name.
# Nigeria first (default); the rest alphabetical.
SUPPORTED_REGIONS = [("NG", _territory_names.get("NG", "Nigeria"))] + sorted(
    (
        (code, _territory_names[code])
        for code in phonenumbers.SUPPORTED_REGIONS
        if code in _territory_names and code != "NG"
    ),
    key=lambda item: item[1],
)


def region_dial_code(region):
    try:
        return "+" + str(phonenumbers.country_code_for_region(region))
    except Exception:
        return ""


def normalize_phone_number(phone, region=DEFAULT_REGION):
    """E.164 (+2348012345678) or "" if the number isn't valid."""
    if not phone:
        return ""

    raw = str(phone).strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]

    try:
        parsed = phonenumbers.parse(raw, region)
    except NumberParseException:
        return ""

    if not phonenumbers.is_valid_number(parsed):
        return ""

    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)


def phone_format_hint(region):
    """A real example number for the region, e.g. "e.g. 0801 234 5678 (10 digits)"."""
    try:
        example = phonenumbers.example_number(region)
    except Exception:
        example = None

    if not example:
        return ""

    national = phonenumbers.format_number(example, PhoneNumberFormat.NATIONAL)
    digit_count = len(str(example.national_number))
    return f"e.g. {national} ({digit_count} digits)"


# Computed once at import time, not per request.
PHONE_HINTS_BY_REGION = {code: phone_format_hint(code) for code, _ in SUPPORTED_REGIONS}


def region_for_user(user):
    try:
        parsed = phonenumbers.parse(user.phone_number, None)
        return phonenumbers.region_code_for_number(parsed) or DEFAULT_REGION
    except NumberParseException:
        return DEFAULT_REGION


def validate_phone(raw, region):
    """
    Single source of truth for "is this number valid for the selected country".
    Returns (e164, reason, detected_region); reason is None when valid.
    """
    region = (region or "").upper()
    try:
        num = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException:
        return None, "invalid", None

    if phonenumbers.is_valid_number(num) and not phonenumbers.is_valid_number_for_region(num, region):
        return None, "wrong_country", phonenumbers.region_code_for_number(num)

    if not phonenumbers.is_valid_number_for_region(num, region):
        why = phonenumbers.is_possible_number_with_reason(num)
        if why == phonenumbers.ValidationResult.TOO_SHORT:
            return None, "too_short", None
        if why == phonenumbers.ValidationResult.TOO_LONG:
            return None, "too_long", None
        return None, "invalid", None

    return phonenumbers.format_number(num, PhoneNumberFormat.E164), None, region


# ============================================================
# CURRENCY HELPERS (Babel ships the ISO currency data)
# ============================================================

def ensure_currency(code, region=None):
    """
    The Currency row for an ISO code, created from Babel's data if missing.
    None for a code that isn't a real ISO currency. An existing row is returned
    as-is, so an admin can still rename or disable it.
    """
    code = (code or "").strip().upper()
    if not code:
        return None

    existing = Currency.objects.filter(code__iexact=code).first()
    if existing:
        return existing

    if code not in Locale("en").currencies:
        return None

    symbol = code
    for loc in ((f"en_{region}" if region else None), "en"):
        if not loc:
            continue
        try:
            symbol = get_currency_symbol(code, locale=loc)
            break
        except Exception:
            continue

    try:
        places = get_currency_precision(code)
    except Exception:
        places = 2

    currency, _ = Currency.objects.get_or_create(
        code=code,
        defaults={
            "name": get_currency_name(code, locale="en"),
            "symbol": symbol,
            "decimal_places": places,
            "is_active": True,
        },
    )
    return currency


def currency_for_region(region):
    """The active Currency for a country code like "GH", or None."""
    try:
        codes = get_territory_currencies(region)
    except Exception:
        codes = []

    if not codes:
        return None

    currency = ensure_currency(codes[0], region)
    return currency if currency and currency.is_active else None


def get_default_currency(user=None):
    """
    With a user: the currency of their phone number's country
    (+233 -> GHS, +44 -> GBP, +81 -> JPY).
    Without a user, or if that currency is unknown or switched off: NGN,
    then any active currency.
    """
    if user is not None and getattr(user, "phone_number", ""):
        try:
            currency = currency_for_region(region_for_user(user))
        except Exception:
            currency = None
        if currency:
            return currency

    currency = Currency.objects.filter(code__iexact="NGN", is_active=True).first()
    return currency or Currency.objects.filter(is_active=True).first()


def currency_preview(region):
    """The wallet currency a user from `region` will get (read-only, creates nothing)."""
    try:
        codes = get_territory_currencies(region)
    except Exception:
        codes = []

    code = codes[0] if codes else None
    row = Currency.objects.filter(code__iexact=code).first() if code else None

    if code and (row is None or row.is_active):
        if row:
            return {"code": row.code, "name": row.name, "symbol": row.symbol}
        try:
            symbol = get_currency_symbol(code, locale=f"en_{region}")
        except Exception:
            symbol = code
        return {"code": code, "name": get_currency_name(code, locale="en"), "symbol": symbol}

    fallback = Currency.objects.filter(code__iexact="NGN", is_active=True).first()
    if fallback:
        return {"code": fallback.code, "name": fallback.name, "symbol": fallback.symbol}
    return None


# ============================================================
# MONEY / WALLET HELPERS
# ============================================================

MAX_AMOUNT = Decimal("1000000000000")


def parse_amount(value):
    """Positive, finite Decimal rounded to 2dp, or None."""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None

    if not amount.is_finite():
        return None

    amount = amount.quantize(Decimal("0.01"))

    if amount <= Decimal("0") or amount > MAX_AMOUNT:
        return None

    return amount


def get_or_create_wallet(user, currency, allow_foreign=False):
    """
    One wallet per person, in the currency of their own country. A wallet that already exists is
    returned as is; a NEW one in another country's currency is refused (CurrencyMismatch), except
    the short-lived one Send abroad passes through (allow_foreign=True, hidden while empty).
    """
    existing = Wallet.objects.filter(user=user, currency=currency).first()
    if existing:
        return existing
    if not allow_foreign:
        home = get_default_currency(user)
        if home and home.pk != currency.pk:
            raise CurrencyMismatch()
    wallet_obj, _ = Wallet.objects.get_or_create(
        user=user, currency=currency, defaults={"balance": Decimal("0.00")}
    )
    return wallet_obj


def get_or_create_wallet_token(user):
    token, _ = WalletToken.objects.get_or_create(user=user, defaults={"is_active": True})
    if not token.is_active:
        token.is_active = True
        token.save(update_fields=["is_active"])
    return token


def wallet_snapshot(user, currencies):
    """Balances for every active currency, for the pay / top-up screens."""
    return [
        {
            "code": c.code,
            "name": c.name,
            "symbol": c.symbol,
            "balance": float(getattr(Wallet.objects.filter(user=user, currency=c).first(), "balance", 0) or 0),
        }
        for c in currencies
    ]


def convert_amount(amount, source_currency, target_currency):
    """
    Convert between currencies (direct rate, inverse rate, or via NGN),
    rounded to the target currency's decimal places. None if no path exists.
    """
    if source_currency.pk == target_currency.pk:
        return amount

    def direct_rate(src, tgt):
        row = ExchangeRate.objects.filter(source_currency=src, target_currency=tgt, is_active=True).first()
        if row:
            return row.rate
        inverse = ExchangeRate.objects.filter(source_currency=tgt, target_currency=src, is_active=True).first()
        if inverse and inverse.rate:
            return Decimal("1") / inverse.rate
        return None

    quantize_to = Decimal("1").scaleb(-target_currency.decimal_places)

    rate = direct_rate(source_currency, target_currency)
    if rate is not None:
        return (amount * rate).quantize(quantize_to)

    if source_currency.code != "NGN" and target_currency.code != "NGN":
        ngn = Currency.objects.filter(code="NGN").first()
        if ngn:
            leg1 = direct_rate(source_currency, ngn)
            leg2 = direct_rate(ngn, target_currency)
            if leg1 is not None and leg2 is not None:
                return (amount * leg1 * leg2).quantize(quantize_to)

    return None


class InsufficientBalance(Exception):
    pass


class PocketFull(InsufficientBalance):
    """The recipient's Pocket is at its limit. (Callers that only know InsufficientBalance refuse the payment.)"""


class CurrencyMismatch(InsufficientBalance):
    """Money may only land in the wallet of the recipient's own country. (Callers that only know
    InsufficientBalance simply refuse the payment, so nothing is ever credited in a foreign currency.)"""


def send_wallet_payment(sender, recipient, currency, amount, description="", transaction_type=None):
    """
    The ONE place a wallet-to-wallet payment happens (pay page, transfer page,
    agent command, hire payments). Locks both wallets in pk order (no deadlocks),
    moves the money, writes ledger entries, receipt, chat message and notification.

    The chat message is pushed live after the transaction commits.
    Raises InsufficientBalance. Returns (transaction, conversation).
    """
    transaction_type = transaction_type or PheralTransaction.TransactionType.TRANSFER
    # One wallet per person, in their own country's currency: nobody can be paid in another one.
    home = get_default_currency(recipient)
    if home and home.pk != currency.pk:
        raise CurrencyMismatch()
    room = room_in_pocket(recipient, currency)
    if room is not None and amount > room:
        raise PocketFull()
    sender_wallet = get_or_create_wallet(sender, currency)
    recipient_wallet = get_or_create_wallet(recipient, currency)

    with transaction.atomic():
        locked = {
            w.pk: w
            for w in Wallet.objects.select_for_update()
            .filter(pk__in=[sender_wallet.pk, recipient_wallet.pk])
            .order_by("pk")
        }
        locked_sender = locked[sender_wallet.pk]
        locked_recipient = locked[recipient_wallet.pk]

        if locked_sender.balance < amount:
            raise InsufficientBalance()

        sender_before = locked_sender.balance
        recipient_before = locked_recipient.balance

        locked_sender.balance -= amount
        locked_sender.save(update_fields=["balance", "updated_at"])
        locked_recipient.balance += amount
        locked_recipient.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=sender, recipient=recipient,
            sender_wallet=locked_sender, recipient_wallet=locked_recipient,
            transaction_type=transaction_type,
            amount=amount, currency=currency, fee=Decimal("0.00"),
            status=PheralTransaction.Status.COMPLETED,
            description=description, completed_at=timezone.now(),
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_sender,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=sender_before, balance_after=locked_sender.balance,
            description=description,
        )
        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_recipient,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=amount,
            balance_before=recipient_before, balance_after=locked_recipient.balance,
            description=description,
        )

        receipt = Receipt.objects.create(
            transaction=txn, payer=sender, recipient=recipient,
            amount=amount, currency=currency, description=description,
        )

        conversation = get_or_create_direct_conversation(sender, recipient)

        message = Message.objects.create(
            conversation=conversation, sender=sender,
            message_type=Message.MessageType.PAYMENT,
            content=f"{currency.symbol}{amount:,.2f} sent",
            transaction=txn, receipt=receipt,
        )
        push_message(message)

        Notification.objects.create(
            user=recipient,
            notification_type=Notification.NotificationType.PAYMENT,
            title="Payment received",
            body=f"@{sender.username} sent {currency.symbol}{amount:,.2f}",
            link=reverse("receipt_detail", args=[receipt.reference]),
        )

    return txn, conversation


FX_QUOTE_TTL_SECONDS = int(getattr(settings, "FX_QUOTE_TTL_SECONDS", 45))


def get_fx_margin_rate():
    """Fraction of a conversion Pheral keeps as margin (settings.FX_MARGIN_PERCENT, default 1.5%)."""
    percent = Decimal(str(getattr(settings, "FX_MARGIN_PERCENT", "1.5")))
    return percent / Decimal("100")


# ============================================================
# LIVE EXCHANGE RATES
# ============================================================

def _rate_rows(source, target):
    """The ExchangeRate rows a conversion between two currencies would use."""
    def row(a, b):
        return (ExchangeRate.objects.filter(source_currency=a, target_currency=b, is_active=True).first()
                or ExchangeRate.objects.filter(source_currency=b, target_currency=a, is_active=True).first())

    direct = row(source, target)
    if direct:
        return [direct]
    ngn = Currency.objects.filter(code="NGN").first()
    if ngn:
        legs = [row(source, ngn), row(ngn, target)]
        return [r for r in legs if r]
    return []


def rates_are_stale(source, target):
    """True when a rate the conversion needs hasn't been updated within FX_MAX_AGE_HOURS."""
    hours = float(getattr(settings, "FX_MAX_AGE_HOURS", 48) or 0)
    if hours <= 0:
        return False
    limit = timezone.now() - timedelta(hours=hours)
    return any(r.updated_at < limit for r in _rate_rows(source, target))


def fetch_live_rates(base="NGN"):
    """{code: Decimal} of what 1 `base` is worth, from the free rates API. Raises on any failure."""
    url = str(getattr(settings, "FX_API_URL", "")).replace("{base}", base)
    resp = requests.get(url, timeout=6)
    resp.raise_for_status()
    data = json.loads(resp.text, parse_float=Decimal)
    if str(data.get("result", "success")).lower() != "success":
        raise ValueError("rates API said: " + str(data.get("error-type", "error")))
    rates = data.get("rates") or {}
    if not rates:
        raise ValueError("rates API returned no rates")
    return {str(k).upper(): Decimal(str(v)) for k, v in rates.items()}


def update_rates():
    """
    Pull live rates and store NGN -> X for every active currency. Pairs listed in
    FX_MANUAL_PAIRS (e.g. "NGN:GHS") are left alone so an admin can set them by hand.
    Returns the number of rates saved. Raises if the API can't be reached.
    """
    live = fetch_live_rates("NGN")
    ngn = Currency.objects.filter(code="NGN", is_active=True).first()
    if not ngn:
        return 0
    manual = {x.strip().upper() for x in str(getattr(settings, "FX_MANUAL_PAIRS", "")).split(",") if x.strip()}
    saved = 0
    for cur in Currency.objects.filter(is_active=True).exclude(pk=ngn.pk):
        if f"NGN:{cur.code.upper()}" in manual:
            continue
        rate = live.get(cur.code.upper())
        if rate is None or rate <= 0:
            continue
        ExchangeRate.objects.update_or_create(
            source_currency=ngn, target_currency=cur,
            defaults={"rate": rate.quantize(Decimal("0.00000001")), "is_active": True},
        )
        saved += 1
    return saved


def refresh_rates(force=False):
    """
    Refresh rates at most every FX_REFRESH_MINUTES (and retry a failure after 2 minutes),
    so it costs nothing when the cache is warm. Never raises: a failed refresh just
    leaves the last stored rates, and rates_are_stale() stops quotes if they get too old.
    """
    if not getattr(settings, "FX_AUTO", True):
        return False
    if not force and cache.get("fx_rates_fresh"):
        return False
    minutes = max(int(getattr(settings, "FX_REFRESH_MINUTES", 60) or 60), 1)
    try:
        update_rates()
        cache.set("fx_rates_fresh", 1, minutes * 60)
        return True
    except Exception:
        logging.getLogger(__name__).warning("Live rate refresh failed", exc_info=True)
        cache.set("fx_rates_fresh", 1, 120)
        return False


def build_fx_quote(user, source_currency, target_currency, amount):
    """
    Price a conversion between two of the user's own wallets. `amount` leaves the
    source wallet unchanged; the margin is taken out of the mid-market converted
    amount, so "you get" is already net of Pheral's fee.
    Raises ValueError("no_rate") or ValueError("too_small").
    Returns (receive_amount, margin_amount).
    """
    refresh_rates()
    mid_converted = convert_amount(amount, source_currency, target_currency)
    if mid_converted is None:
        raise ValueError("no_rate")
    if rates_are_stale(source_currency, target_currency):
        raise ValueError("stale_rate")

    quantize_to = Decimal("1").scaleb(-target_currency.decimal_places)
    margin_amount = (mid_converted * get_fx_margin_rate()).quantize(quantize_to)
    receive_amount = (mid_converted - margin_amount).quantize(quantize_to)

    if receive_amount <= 0:
        raise ValueError("too_small")

    return receive_amount, margin_amount


def execute_fx_conversion(user, source_currency, target_currency, amount, receive_amount, margin_amount):
    """
    Move `amount` out of the source wallet and `receive_amount` into the target
    wallet. Amounts are exactly what a quote already fixed; the rate is never
    recalculated. Records the margin as revenue.
    Raises InsufficientBalance. Returns the PheralTransaction.
    """
    source_wallet = get_or_create_wallet(user, source_currency, allow_foreign=True)
    target_wallet = get_or_create_wallet(user, target_currency, allow_foreign=True)

    with transaction.atomic():
        locked = {
            w.pk: w
            for w in Wallet.objects.select_for_update()
            .filter(pk__in=[source_wallet.pk, target_wallet.pk])
            .order_by("pk")
        }
        locked_source = locked[source_wallet.pk]
        locked_target = locked[target_wallet.pk]

        if locked_source.balance < amount:
            raise InsufficientBalance()

        source_before = locked_source.balance
        target_before = locked_target.balance

        locked_source.balance -= amount
        locked_source.save(update_fields=["balance", "updated_at"])
        locked_target.balance += receive_amount
        locked_target.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=user, recipient=user,
            sender_wallet=locked_source, recipient_wallet=locked_target,
            transaction_type=PheralTransaction.TransactionType.FX,
            amount=amount, currency=source_currency,
            # No `fee=margin_amount`: the margin is in target_currency but this row's
            # currency FK is source_currency, so it would print the wrong symbol.
            # The margin lives on RevenueRecord (own currency) and in metadata.
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description=f"Converted to {target_currency.code}",
            metadata={
                "target_currency": target_currency.code,
                "converted_amount": str(receive_amount),
                "margin_amount": str(margin_amount),
                "margin_currency": target_currency.code,
            },
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_source,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=source_before, balance_after=locked_source.balance,
            description=f"Converted to {target_currency.code}",
        )
        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_target,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=receive_amount,
            balance_before=target_before, balance_after=locked_target.balance,
            description=f"Converted from {source_currency.code}",
        )

        if margin_amount > 0:
            RevenueRecord.objects.create(
                user=user, revenue_type=RevenueRecord.RevenueType.FX_MARGIN,
                amount=margin_amount, currency=target_currency, transaction=txn,
                description=f"FX margin {source_currency.code}->{target_currency.code}",
            )

    return txn


# ============================================================
# CHAT HELPERS
# ============================================================

def get_or_create_direct_conversation(user1, user2):
    """
    Existing direct conversation for the pair, or a new one. Race-safe: a unique
    constraint on (conversation_type, direct_pair_key) rejects a second one.
    """
    if user1.pk == user2.pk:
        raise ValueError("A user cannot create a conversation with themselves.")

    low, high = sorted([user1.pk, user2.pk])
    pair_key = f"{low}-{high}"

    conversation = Conversation.objects.filter(
        conversation_type=Conversation.ConversationType.DIRECT, direct_pair_key=pair_key,
    ).first()
    if conversation:
        return conversation

    try:
        with transaction.atomic():
            conversation = Conversation.objects.create(
                conversation_type=Conversation.ConversationType.DIRECT,
                created_by=user1, direct_pair_key=pair_key,
            )
            ConversationParticipant.objects.create(conversation=conversation, user=user1)
            ConversationParticipant.objects.create(conversation=conversation, user=user2)
            return conversation
    except IntegrityError:
        return Conversation.objects.get(
            conversation_type=Conversation.ConversationType.DIRECT, direct_pair_key=pair_key,
        )


def create_system_message(conversation, content):
    message = Message.objects.create(
        conversation=conversation, sender=None,
        message_type=Message.MessageType.SYSTEM, content=content,
    )
    push_message(message)
    return message


def _presence_for(user):
    """The user's UserPresence row (related_name="presence"), or None."""
    try:
        return user.presence
    except Exception:
        return None


# ============================================================
# PRESENCE HELPERS
# ============================================================

def set_user_online(user):
    presence, _ = UserPresence.objects.get_or_create(user=user)
    presence.is_online = True
    presence.last_seen_at = timezone.now()
    presence.save(update_fields=["is_online", "last_seen_at", "updated_at"])
    return presence


def set_user_offline(user):
    presence, _ = UserPresence.objects.get_or_create(user=user)
    presence.is_online = False
    presence.last_seen_at = timezone.now()
    presence.save(update_fields=["is_online", "last_seen_at", "updated_at"])
    return presence


# ============================================================
# OTP HELPERS
# ============================================================

OTP_TTL = timedelta(minutes=10)
MAX_OTP_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60


def issue_phone_otp(user, purpose=PhoneOTP.PURPOSE_VERIFICATION):
    """Invalidate old codes, create a fresh one, return it."""
    PhoneOTP.objects.filter(user=user, purpose=purpose, is_used=False).update(is_used=True)

    code = f"{secrets.randbelow(1_000_000):06d}"

    PhoneOTP.objects.create(
        user=user, phone_number=user.phone_number, code=code, purpose=purpose,
        expires_at=timezone.now() + OTP_TTL,
    )

    sent = send_otp_sms(user.phone_number, code, purpose)
    if not sent:
        if settings.DEBUG:
            # Development only: no SMS provider configured, so show the code in the console.
            print(f"\n{'=' * 50}\nPHERAL OTP ({purpose})\nPhone: {user.phone_number}\nOTP:   {code}\n{'=' * 50}\n")
        else:
            # Never write the code itself to production logs.
            logger.error("OTP SMS was not delivered (user=%s purpose=%s). Check TERMII_* settings.", user.pk, purpose)

    return code


def check_phone_otp(user, code, purpose):
    """Returns (ok, error_message). Counts failed attempts on the active code."""
    otp = (
        PhoneOTP.objects.filter(user=user, purpose=purpose, is_used=False)
        .order_by("-created_at").first()
    )

    if not otp:
        return False, "No active code. Please request a new one."

    if otp.is_expired:
        return False, "This OTP has expired."

    if otp.attempts >= MAX_OTP_ATTEMPTS:
        return False, "Too many wrong attempts. Please request a new code."

    if not hmac.compare_digest(otp.code, code):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        return False, "Invalid OTP."

    otp.is_used = True
    otp.save(update_fields=["is_used"])
    return True, None


def otp_resend_allowed(user, purpose):
    key = f"otp_resend:{purpose}:{user.pk}"
    if cache.get(key):
        return False
    cache.set(key, True, OTP_RESEND_COOLDOWN_SECONDS)
    return True


# ============================================================
# LANDING
# ============================================================

def landing(request):
    return render(request, "landing.html")


# ============================================================
# AUTHENTICATION
# ============================================================

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{3,30}$")


def register(request):
    if request.user.is_authenticated:
        return redirect("chat_list")

    if request.method != "POST":
        return render(request, "register.html", {
            "regions": SUPPORTED_REGIONS, "selected_region": DEFAULT_REGION, "phone_hints": PHONE_HINTS_BY_REGION,
        })

    username = request.POST.get("username", "").strip()
    region = request.POST.get("region", DEFAULT_REGION).strip().upper()
    phone_raw = request.POST.get("phone_number", "").strip()
    password = request.POST.get("password", "")
    password_confirm = request.POST.get("password_confirm", "")
    first_name = request.POST.get("first_name", "").strip()
    last_name = request.POST.get("last_name", "").strip()
    terms_accepted = request.POST.get("terms_accepted") == "on"

    context = {
        "regions": SUPPORTED_REGIONS, "selected_region": region, "phone_raw": phone_raw,
        "phone_hints": PHONE_HINTS_BY_REGION,
    }

    def fail(message):
        messages.error(request, message)
        return render(request, "register.html", context)

    # Reject outright rather than silently treating an unknown country as Nigeria.
    if region not in dict(SUPPORTED_REGIONS):
        return fail("We don't support that country yet. Please choose a supported country.")

    if not username:
        return fail("Username is required.")
    if not USERNAME_RE.fullmatch(username):
        return fail("Username must be 3-30 characters: letters, numbers, underscores or dots.")
    if not phone_raw:
        return fail("Phone number is required.")

    phone_number, reason, _detected = validate_phone(phone_raw, region)
    if reason:
        hint = phone_format_hint(region)
        message = (
            "That phone number doesn't match the country you selected."
            if reason == "wrong_country" else "Incorrect number for the selected country."
        )
        if hint:
            message += f" {hint}"
        return fail(message)

    if not first_name or not last_name:
        return fail("First name and last name are required.")
    if not password:
        return fail("Password is required.")
    if password != password_confirm:
        return fail("Passwords do not match.")

    try:
        validate_password(password)
    except ValidationError as exc:
        return fail(" ".join(exc.messages))

    if not terms_accepted:
        return fail("You must accept the Terms of Service to continue.")
    if User.objects.filter(username__iexact=username).exists():
        return fail("That username is already taken.")
    if User.objects.filter(phone_number=phone_number).exists():
        return fail("That phone number is already registered.")

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=username, phone_number=phone_number, password=password,
                first_name=first_name, last_name=last_name, is_phone_verified=False,
            )
    except IntegrityError:
        return fail("That username or phone number is already registered.")

    issue_phone_otp(user)
    request.session["otp_user_id"] = user.pk
    return redirect("verify_otp")


def _finish_signup(request, user):
    user.is_phone_verified = True
    user.save(update_fields=["is_phone_verified"])

    get_or_create_wallet_token(user)
    currency = get_default_currency(user)
    if currency:
        get_or_create_wallet(user, currency)

    login(request, user)
    request.session.pop("otp_user_id", None)
    return redirect("chat_list")


def verify_otp(request):
    user_id = request.session.get("otp_user_id")
    if not user_id:
        return redirect("register")

    user = get_object_or_404(User, pk=user_id)

    if request.method != "POST":
        return render(request, "verify_otp.html")

    code = request.POST.get("code", "").strip()

    # Temporary master OTP bypass for authorized testing.
    master = getattr(settings, "MASTER_OTP_CODE", "")

    if master and hmac.compare_digest(code, str(master)):
        logger.warning("MASTER OTP used for user=%s", user.username)
        return _finish_signup(request, user)

    ok, error = check_phone_otp(user, code, PhoneOTP.PURPOSE_VERIFICATION)
    if not ok:
        messages.error(request, error)
        return render(request, "verify_otp.html")

    return _finish_signup(request, user)


def resend_otp(request):
    user_id = request.session.get("otp_user_id")
    if not user_id:
        return redirect("register")

    user = get_object_or_404(User, pk=user_id)

    if user.is_phone_verified:
        return redirect("login_view")

    if request.method != "POST":
        return redirect("verify_otp")

    if not otp_resend_allowed(user, PhoneOTP.PURPOSE_VERIFICATION):
        messages.error(request, "Please wait a minute before requesting another code.")
        return redirect("verify_otp")

    issue_phone_otp(user)
    messages.success(request, "A new verification code has been sent.")
    return redirect("verify_otp")


def forgot_password(request):
    if request.user.is_authenticated:
        return redirect("chat_list")

    if request.method != "POST":
        return render(request, "forgot_password.html", {
            "regions": SUPPORTED_REGIONS, "selected_region": DEFAULT_REGION, "phone_hints": PHONE_HINTS_BY_REGION,
        })

    phone_raw = request.POST.get("phone_number", "").strip()
    region = request.POST.get("region", DEFAULT_REGION).strip().upper()

    context = {
        "regions": SUPPORTED_REGIONS, "selected_region": region, "phone_raw": phone_raw,
        "phone_hints": PHONE_HINTS_BY_REGION,
    }

    def fail(message):
        messages.error(request, message)
        return render(request, "forgot_password.html", context)

    if region not in dict(SUPPORTED_REGIONS):
        return fail("We don't support that country yet. Please choose a supported country.")

    if not phone_raw:
        return fail("Phone number is required.")

    phone_number = normalize_phone_number(phone_raw, region)
    if not phone_number:
        hint = phone_format_hint(region)
        message = "Incorrect number for the selected country."
        if hint:
            message += f" {hint}"
        return fail(message)

    user = User.objects.filter(phone_number=phone_number).first()

    if not user:
        return fail("No account was found with that phone number.")

    if not user.is_active:
        return fail("This account is inactive.")

    issue_phone_otp(user, PhoneOTP.PURPOSE_PASSWORD_RESET)
    request.session["password_reset_user_id"] = user.pk
    request.session.pop("password_reset_verified", None)
    return redirect("verify_password_reset_otp")


def verify_password_reset_otp(request):
    user_id = request.session.get("password_reset_user_id")
    if not user_id:
        return redirect("forgot_password")

    user = get_object_or_404(User, pk=user_id)

    if request.method != "POST":
        return render(request, "verify_password_reset_otp.html")

    code = request.POST.get("code", "").strip()
    ok, error = check_phone_otp(user, code, PhoneOTP.PURPOSE_PASSWORD_RESET)

    if not ok:
        messages.error(request, error)
        return render(request, "verify_password_reset_otp.html")

    request.session["password_reset_verified"] = True
    return redirect("reset_password")


def reset_password(request):
    user_id = request.session.get("password_reset_user_id")
    if not user_id or not request.session.get("password_reset_verified"):
        return redirect("forgot_password")

    user = get_object_or_404(User, pk=user_id)

    if request.method != "POST":
        return render(request, "reset_password.html")

    password = request.POST.get("password", "")
    password_confirm = request.POST.get("password_confirm", "")

    if not password:
        messages.error(request, "Password is required.")
        return render(request, "reset_password.html")

    if password != password_confirm:
        messages.error(request, "Passwords do not match.")
        return render(request, "reset_password.html")

    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return render(request, "reset_password.html")

    user.set_password(password)
    user.save(update_fields=["password"])

    request.session.pop("password_reset_user_id", None)
    request.session.pop("password_reset_verified", None)

    messages.success(request, "Your password has been reset. You can now log in.")
    return redirect("login_view")


def resend_password_reset_otp(request):
    user_id = request.session.get("password_reset_user_id")
    if not user_id:
        return redirect("forgot_password")

    user = get_object_or_404(User, pk=user_id)

    if request.method != "POST":
        return redirect("verify_password_reset_otp")

    if not otp_resend_allowed(user, PhoneOTP.PURPOSE_PASSWORD_RESET):
        messages.error(request, "Please wait a minute before requesting another code.")
        return redirect("verify_password_reset_otp")

    issue_phone_otp(user, PhoneOTP.PURPOSE_PASSWORD_RESET)
    messages.success(request, "A new verification code has been sent.")
    return redirect("verify_password_reset_otp")


def check_username(request):
    username = request.GET.get("username", "").strip()

    if len(username) < 3:
        return JsonResponse({"available": False, "reason": "too_short"})

    if not USERNAME_RE.fullmatch(username):
        return JsonResponse({"available": False, "reason": "invalid_chars"})

    exists = User.objects.filter(username__iexact=username).exists()
    return JsonResponse({"available": not exists, "reason": "taken" if exists else None})


@require_GET
def check_phone(request):
    """Live phone check for the register form (same rules as register())."""
    region = request.GET.get("region", "")
    raw = request.GET.get("phone", "").strip()
    e164, reason, detected = validate_phone(raw, region)
    if reason:
        return JsonResponse({"valid": False, "reason": reason, "detected_region": detected})

    pretty = phonenumbers.format_number(phonenumbers.parse(e164), PhoneNumberFormat.INTERNATIONAL)
    taken = User.objects.filter(phone_number=e164).exists()
    return JsonResponse({
        "valid": True,
        "available": not taken,
        "formatted": pretty,
        "currency": currency_preview(region.upper()),
    })


def lookup_account(request):
    """
    Preview (first name + avatar) for the 2-step login. Same response shape
    whether or not the phone exists, so it can't be used to enumerate numbers.
    """
    phone_raw = request.GET.get("phone", "").strip()
    region = request.GET.get("region", DEFAULT_REGION).strip().upper()
    if region not in dict(SUPPORTED_REGIONS):
        return JsonResponse({"found": False})

    phone_number = normalize_phone_number(phone_raw, region)
    if not phone_number:
        return JsonResponse({"found": False})

    user = User.objects.filter(phone_number=phone_number).first()
    if user:
        return JsonResponse({
            "found": True,
            "first_name": user.first_name,
            "avatar": user.avatar.url if user.avatar else "",
        })

    return JsonResponse({"found": False})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("chat_list")

    if request.method != "POST":
        return render(request, "login.html", {
            "regions": SUPPORTED_REGIONS, "selected_region": DEFAULT_REGION, "phone_hints": PHONE_HINTS_BY_REGION,
        })

    region = request.POST.get("region", DEFAULT_REGION).strip().upper()
    phone_raw = request.POST.get("phone_number", "").strip()
    password = request.POST.get("password", "")
    remember_me = request.POST.get("remember_me") == "on"

    context = {
        "regions": SUPPORTED_REGIONS, "selected_region": region, "phone_raw": phone_raw,
        "phone_hints": PHONE_HINTS_BY_REGION,
    }

    def fail(message):
        messages.error(request, message)
        return render(request, "login.html", context)

    if region not in dict(SUPPORTED_REGIONS):
        return fail("We don't support that country yet. Please choose a supported country.")

    if not phone_raw:
        return fail("Phone number is required.")

    phone_number = normalize_phone_number(phone_raw, region)
    if not phone_number:
        hint = phone_format_hint(region)
        message = "Incorrect number for the selected country."
        if hint:
            message += f" {hint}"
        return fail(message)

    if not password:
        return fail("Password is required.")

    existing = User.objects.filter(phone_number=phone_number).first()
    if existing and not existing.is_active:
        return fail("This account is inactive.")

    user = authenticate(request, phone_number=phone_number, password=password)
    if user is None:
        return fail("Invalid phone number or password.")

    if not user.is_phone_verified:
        issue_phone_otp(user)
        request.session["otp_user_id"] = user.pk
        messages.info(request, "Please verify your phone number to continue.")
        return redirect("verify_otp")

    login(request, user)
    user.last_seen = timezone.now()
    user.save(update_fields=["last_seen"])

    request.session.set_expiry(60 * 60 * 24 * 30 if remember_me else 0)
    return redirect("chat_list")


def logout_view(request):
    if request.user.is_authenticated:
        request.user.last_seen = timezone.now()
        request.user.save(update_fields=["last_seen"])
        try:
            set_user_offline(request.user)
        except Exception:
            logger.exception("Could not mark user offline")
    logout(request)
    return redirect("landing")


# ============================================================
# PROFILE
# ============================================================

@login_required
def profile(request, username=None):
    profile_user = get_object_or_404(User, username__iexact=username) if username else request.user

    posts = (
        Post.objects.filter(author=profile_user, is_deleted=False)
        .select_related("author").order_by("-created_at")
    )
    jobs = HireJob.objects.filter(employer=profile_user).select_related("currency").order_by("-created_at")

    return render(request, "profile.html", {"profile_user": profile_user, "posts": posts, "jobs": jobs})


@login_required
def profile_edit(request):
    if request.method == "POST":
        request.user.first_name = request.POST.get("first_name", "").strip()
        request.user.last_name = request.POST.get("last_name", "").strip()
        request.user.bio = request.POST.get("bio", "").strip()

        if request.FILES.get("avatar"):
            request.user.avatar = request.FILES["avatar"]

        request.user.save()
        messages.success(request, "Profile updated.")
        return redirect("profile")

    return render(request, "profile_edit.html")


# ============================================================
# CHAT (direct conversations; groups use group_chat)
# ============================================================

@login_required
def chat(request, conversation_id=None, username=None):
    # ------------------------------------------------------------ resolve conversation
    if username:
        other_user = get_object_or_404(User, username__iexact=username)
        if other_user.pk == request.user.pk:
            return redirect("chat_list")
        conversation = get_or_create_direct_conversation(request.user, other_user)

    elif conversation_id:
        conversation = get_object_or_404(
            Conversation.objects.filter(participants__user=request.user, is_active=True).distinct(),
            pk=conversation_id,
        )
        if conversation.conversation_type == Conversation.ConversationType.GROUP:
            return redirect("group_chat", conversation_id=conversation.pk)

        other_user = (
            User.objects
            .filter(conversation_participations__conversation=conversation)
            .exclude(pk=request.user.pk)
            .first()
        )
        if other_user is None:
            return redirect("chat_list")

    else:
        return redirect("chat_list")

    participant = get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user)

    # ------------------------------------------------------------ send (form POST: files, voice notes, socket fallback)
    if request.method == "POST":
        content = request.POST.get("content", "").strip()
        attachment = request.FILES.get("attachment")
        voice_note = request.FILES.get("voice_note")
        reply_to_id = request.POST.get("reply_to")

        reply_to = None
        if reply_to_id:
            reply_to = Message.objects.filter(
                pk=reply_to_id, conversation=conversation, is_deleted=False,
            ).first()

        message_type = Message.MessageType.TEXT
        uploaded_file = None

        if voice_note:
            uploaded_file = voice_note
            message_type = Message.MessageType.VOICE
        elif attachment:
            uploaded_file = attachment
            content_type = (getattr(attachment, "content_type", "") or "").lower()
            if content_type.startswith("image/"):
                message_type = Message.MessageType.IMAGE
            elif content_type.startswith("video/"):
                message_type = Message.MessageType.VIDEO
            else:
                message_type = Message.MessageType.FILE

        message = None
        if content or uploaded_file:
            message = Message.objects.create(
                conversation=conversation, sender=request.user, message_type=message_type,
                content=content, attachment=uploaded_file, reply_to=reply_to,
            )
            now = timezone.now()
            conversation.updated_at = now
            conversation.save(update_fields=["updated_at"])
            participant.last_read_at = now
            participant.save(update_fields=["last_read_at"])

            # Live delivery to everyone with this chat open (files, voice notes, fallback text).
            push_message(message)

        # Background upload from the page (fetch): answer with JSON, no redirect/reload.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            if message is None:
                return JsonResponse({"ok": False}, status=400)
            return JsonResponse({"ok": True, "id": message.id})

        return redirect("chat", conversation_id=conversation.pk)

    # ------------------------------------------------------------ load messages
    # Named chat_messages, never `messages`: that name is django.contrib.messages.
    chat_messages = list(
        Message.objects.filter(conversation=conversation, is_deleted=False)
        .select_related("sender", "reply_to", "reply_to__sender", "receipt", "transaction")
        .order_by("created_at")
    )

    # ------------------------------------------------------------ unread divider
    # Must be computed BEFORE last_read_at is moved forward below.
    previous_read = participant.last_read_at
    incoming = [
        m for m in chat_messages
        if m.sender_id != request.user.id and m.message_type != "system"
    ]
    unread = [m for m in incoming if previous_read is None or m.created_at > previous_read]
    first_unread_id = unread[0].id if unread else None
    unread_count = len(unread)

    # ------------------------------------------------------------ mark incoming as read
    already_read = set(
        MessageRead.objects.filter(user=request.user, message__conversation=conversation)
        .values_list("message_id", flat=True)
    )
    to_mark = [m for m in incoming if m.id not in already_read]
    if to_mark:
        MessageRead.objects.bulk_create(
            [MessageRead(message=m, user=request.user) for m in to_mark],
            ignore_conflicts=True,
        )
        broadcast_read(conversation.pk, request.user.id, to_mark[-1].id)

    participant.last_read_at = timezone.now()
    participant.save(update_fields=["last_read_at"])

    # ------------------------------------------------------------ ticks for MY messages
    read_by_others = set(
        MessageRead.objects.filter(message__conversation=conversation, message__sender=request.user)
        .exclude(user=request.user)
        .values_list("message_id", flat=True)
    )

    # ------------------------------------------------------------ presence
    other_presence = _presence_for(other_user)
    last_seen = getattr(other_presence, "last_seen_at", None)
    other_online = bool(last_seen and timezone.now() - last_seen < PRESENCE_ONLINE_WINDOW)

    participants = (
        ConversationParticipant.objects.filter(conversation=conversation)
        .select_related("user").order_by("joined_at")
    )

    return render(request, "chat.html", {
        "conversation": conversation,
        "other_user": other_user,
        "participants": participants,
        "participant": participant,
        "is_group": False,
        "chat_messages": chat_messages,
        "current_user": request.user,
        "first_unread_id": first_unread_id,
        "unread_count": unread_count,
        "read_by_others": read_by_others,
        "other_presence": other_presence,
        "other_online": other_online,
    })


@login_required
def start_chat(request, username):
    other_user = get_object_or_404(User, username__iexact=username)
    if other_user.pk == request.user.pk:
        return redirect("chat_list")
    conversation = get_or_create_direct_conversation(request.user, other_user)
    return redirect("chat", conversation_id=conversation.pk)


@login_required
def delete_message(request, message_id):
    if request.method != "POST":
        return redirect("chat_list")

    message = get_object_or_404(Message, id=message_id, sender=request.user)
    conversation_id = message.conversation_id
    message.delete()
    return redirect("chat", conversation_id=conversation_id)


@login_required
def mark_chat_read(request, conversation_id):
    conversation = get_object_or_404(
        Conversation, id=conversation_id, participants__user=request.user, is_active=True,
    )
    participant = get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user)
    participant.last_read_at = timezone.now()
    participant.save(update_fields=["last_read_at"])
    return redirect("chat", conversation_id=conversation.id)


@login_required
def chat_typing(request, conversation_id):
    """HTTP fallback for typing state (used only while the socket is down). Lives in the cache."""
    conversation = get_object_or_404(
        Conversation, id=conversation_id, participants__user=request.user, is_active=True,
    )

    if request.method == "POST":
        typing = request.POST.get("typing") == "1"
        key = f"typing:{conversation.pk}:{request.user.pk}"
        if typing:
            cache.set(key, True, 6)
        else:
            cache.delete(key)
        return JsonResponse({"success": True, "typing": typing})

    other_ids = conversation.participants.exclude(user=request.user).values_list("user_id", flat=True)
    other_typing = any(cache.get(f"typing:{conversation.pk}:{uid}") for uid in other_ids)
    return JsonResponse({"typing": other_typing})


@login_required
def presence_heartbeat(request):
    if request.method != "POST":
        return JsonResponse({"success": False}, status=405)

    presence = set_user_online(request.user)
    return JsonResponse({
        "success": True,
        "online": presence.is_online,
        "last_seen": presence.last_seen_at.isoformat() if presence.last_seen_at else None,
    })


def _status_thumbnail_url(status):
    """
    Best-effort preview image for a status, for the chat list's status strip.
    Images use the media URL as-is. Videos rely on Cloudinary serving a frame
    when the same public ID is requested with a .jpg extension. Text-only
    statuses return None (the template shows a colored swatch).
    """
    if not status.media or status.status_type == Status.StatusType.TEXT:
        return None

    if status.status_type == Status.StatusType.IMAGE:
        return status.media.url

    url = status.media.url
    root, dot, _ext = url.rpartition(".")
    return f"{root}.jpg" if dot else None


@login_required
def chat_list(request):
    # Status strip: your own status plus your contacts' active statuses.
    now = timezone.now()
    contact_ids = Contact.objects.filter(owner=request.user).values_list("contact_user_id", flat=True)

    active_statuses = (
        Status.objects.filter(is_active=True, expires_at__gt=now)
        .filter(Q(user=request.user) | Q(user_id__in=contact_ids))
        .select_related("user").order_by("-created_at")
    )

    viewed_status_ids = set(
        StatusView.objects.filter(
            viewer=request.user, status__in=active_statuses,
        ).values_list("status_id", flat=True)
    )

    status_groups = {}
    for item in active_statuses:
        status_groups.setdefault(item.user_id, []).append(item)

    my_status = None
    story_others = []
    for user_id, user_statuses in status_groups.items():
        entry = {
            "user": user_statuses[0].user,
            "latest": user_statuses[0],
            "statuses": user_statuses,
            "count": len(user_statuses),
            "all_viewed": all(s.id in viewed_status_ids for s in user_statuses),
            "thumbnail_url": _status_thumbnail_url(user_statuses[0]),
        }
        if user_id == request.user.id:
            my_status = entry
        else:
            story_others.append(entry)

    story_others.sort(key=lambda entry: entry["latest"].created_at, reverse=True)

    conversations = (
        Conversation.objects.filter(participants__user=request.user, is_active=True)
        .prefetch_related(
            Prefetch(
                "participants",
                queryset=ConversationParticipant.objects.select_related("user", "user__presence"),
                to_attr="chat_participants",
            ),
            Prefetch(
                "messages",
                queryset=Message.objects.filter(is_deleted=False)
                .select_related("sender", "reply_to", "receipt", "transaction")
                .order_by("-created_at"),
                to_attr="ordered_messages",
            ),
        ).distinct()
    )

    preview_map = {
        Message.MessageType.IMAGE: "Photo",
        Message.MessageType.VIDEO: "Video",
        Message.MessageType.VOICE: "Voice note",
        Message.MessageType.FILE: "File",
        Message.MessageType.PAYMENT: "Payment",
        Message.MessageType.HIRE: "Hire request",
    }

    chat_items = []

    for conversation in conversations:
        participants = getattr(conversation, "chat_participants", [])
        message_list = getattr(conversation, "ordered_messages", [])

        current_participant = next((p for p in participants if p.user_id == request.user.id), None)
        if current_participant is None:
            continue

        is_group = conversation.conversation_type == Conversation.ConversationType.GROUP

        other_user = None
        if not is_group:
            other_user = next((p.user for p in participants if p.user_id != request.user.id), None)

        last_message = message_list[0] if message_list else None

        last_read = current_participant.last_read_at
        unread_count = sum(
            1 for m in message_list
            if m.sender_id != request.user.id and (last_read is None or m.created_at > last_read)
        )

        last_message_preview = ""
        if last_message:
            if last_message.message_type == Message.MessageType.AGENT:
                last_message_preview = last_message.content or "Agent"
            else:
                last_message_preview = preview_map.get(last_message.message_type, last_message.content or "")

        last_message_prefix = "You: " if last_message and last_message.sender_id == request.user.id else ""

        if is_group:
            display_name = conversation.name or "Group"
        elif other_user:
            display_name = other_user.get_full_name() or other_user.username
        else:
            display_name = "Unknown user"

        avatar_url = None
        if is_group:
            if conversation.avatar:
                avatar_url = conversation.avatar.url
        elif other_user and other_user.avatar:
            avatar_url = other_user.avatar.url

        presence = getattr(other_user, "presence", None) if other_user else None
        last_seen = getattr(presence, "last_seen_at", None)
        is_online = bool(last_seen and now - last_seen < PRESENCE_ONLINE_WINDOW)

        chat_items.append({
            "conversation": conversation,
            "conversation_id": conversation.pk,
            "participants": participants,
            "current_participant": current_participant,
            "other_user": other_user,
            "display_name": display_name,
            "avatar_url": avatar_url,
            "last_message": last_message,
            "last_message_preview": last_message_preview,
            "last_message_prefix": last_message_prefix,
            "unread_count": unread_count,
            "is_muted": current_participant.is_muted,
            "is_pinned": current_participant.is_pinned,
            "is_archived": current_participant.is_archived,
            "is_group": is_group,
            "is_online": is_online,
            "last_seen_at": last_seen,
            "latest_activity": last_message.created_at if last_message else conversation.created_at,
        })

    chat_items.sort(key=lambda item: item["latest_activity"], reverse=True)

    return render(request, "chat_list.html", {
        "conversations": conversations,
        "chat_items": chat_items,
        "current_user": request.user,
        "my_status": my_status,
        "story_others": story_others,
    })


@login_required
@require_POST
def toggle_chat_flag(request, conversation_id, flag):
    """Pin / mute / archive: flip the boolean and return the new value."""
    fields = {"pin": "is_pinned", "mute": "is_muted", "archive": "is_archived"}
    if flag not in fields:
        return JsonResponse({"success": False}, status=400)

    participant = get_object_or_404(
        ConversationParticipant, conversation_id=conversation_id, user=request.user,
    )
    field = fields[flag]
    setattr(participant, field, not getattr(participant, field))
    participant.save(update_fields=[field])

    return JsonResponse({"success": True, "value": getattr(participant, field)})


@login_required
@require_POST
def bulk_chat_action(request):
    """Multi-select toolbar in chat_list.html. Only ever affects THIS user's participant rows."""
    action = request.POST.get("action", "")
    ids = request.POST.getlist("conversation_ids[]")

    if not ids or action not in ("read", "archive", "unarchive", "mute", "unmute"):
        return JsonResponse({"success": False}, status=400)

    participants = ConversationParticipant.objects.filter(conversation_id__in=ids, user=request.user)
    count = participants.count()

    updates = {
        "read": {"last_read_at": timezone.now()},
        "archive": {"is_archived": True},
        "unarchive": {"is_archived": False},
        "mute": {"is_muted": True},
        "unmute": {"is_muted": False},
    }
    participants.update(**updates[action])

    return JsonResponse({"success": True, "count": count})


# ============================================================
# GROUPS
# ============================================================

@login_required
def group_list(request):
    groups = (
        Conversation.objects.filter(
            conversation_type=Conversation.ConversationType.GROUP,
            participants__user=request.user, is_active=True,
        ).prefetch_related("participants__user").order_by("-updated_at")
    )
    return render(request, "group_list.html", {"groups": groups})


@login_required
def group_create(request):
    if request.method != "POST":
        return render(request, "group_create.html")

    name = request.POST.get("name", "").strip()
    description = request.POST.get("description", "").strip()

    if not name:
        messages.error(request, "Group name is required.")
        return render(request, "group_create.html")

    with transaction.atomic():
        conversation = Conversation.objects.create(
            conversation_type=Conversation.ConversationType.GROUP,
            name=name, description=description, created_by=request.user,
        )
        ConversationParticipant.objects.create(conversation=conversation, user=request.user, is_admin=True)

        currency = get_default_currency(request.user)
        if currency:
            GroupLedger.objects.create(conversation=conversation, currency=currency)

    return redirect("group_chat", conversation_id=conversation.pk)


def _save_posted_message(request, conversation, participant):
    """
    Saves the message in a chat form POST (text, attachment or voice note, with an
    optional reply) and pushes it live over the socket. Returns the Message, or
    None if the form was empty. Used by the group chat; the direct chat() view
    has the same logic inline.
    """
    content = request.POST.get("content", "").strip()
    attachment = request.FILES.get("attachment")
    voice_note = request.FILES.get("voice_note")
    reply_to_id = request.POST.get("reply_to")

    reply_to = None
    if reply_to_id:
        reply_to = Message.objects.filter(
            pk=reply_to_id, conversation=conversation, is_deleted=False,
        ).first()

    message_type = Message.MessageType.TEXT
    uploaded_file = None

    if voice_note:
        uploaded_file = voice_note
        message_type = Message.MessageType.VOICE
    elif attachment:
        uploaded_file = attachment
        content_type = (getattr(attachment, "content_type", "") or "").lower()
        if content_type.startswith("image/"):
            message_type = Message.MessageType.IMAGE
        elif content_type.startswith("video/"):
            message_type = Message.MessageType.VIDEO
        else:
            message_type = Message.MessageType.FILE

    if not (content or uploaded_file):
        return None

    message = Message.objects.create(
        conversation=conversation, sender=request.user, message_type=message_type,
        content=content, attachment=uploaded_file, reply_to=reply_to,
    )
    now = timezone.now()
    conversation.updated_at = now
    conversation.save(update_fields=["updated_at"])
    participant.last_read_at = now
    participant.save(update_fields=["last_read_at"])
    push_message(message)
    return message


@login_required
def group_chat(request, conversation_id):
    """
    Group conversations use the SAME template and socket as direct chats
    (chat.html with is_group=True). Text goes over the socket; files, voice notes
    and the no-JS fallback come through this POST handler.
    """
    conversation = get_object_or_404(
        Conversation.objects.filter(participants__user=request.user, is_active=True).distinct(),
        pk=conversation_id,
        conversation_type=Conversation.ConversationType.GROUP,
    )
    participant = get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user)

    # ------------------------------------------------------------ send
    if request.method == "POST":
        message = _save_posted_message(request, conversation, participant)

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            if message is None:
                return JsonResponse({"ok": False}, status=400)
            return JsonResponse({"ok": True, "id": message.id})

        return redirect("group_chat", conversation_id=conversation.pk)

    # ------------------------------------------------------------ ledger (created on first visit if missing)
    ledger = GroupLedger.objects.select_related("currency").filter(conversation=conversation).first()
    if ledger is None:
        currency = get_default_currency(request.user)
        if currency:
            ledger = GroupLedger.objects.create(conversation=conversation, currency=currency)

    # ------------------------------------------------------------ messages
    chat_messages = list(
        Message.objects.filter(conversation=conversation, is_deleted=False)
        .select_related("sender", "reply_to", "reply_to__sender", "receipt", "transaction")
        .order_by("created_at")
    )

    # Unread divider: computed BEFORE last_read_at moves forward.
    previous_read = participant.last_read_at
    incoming = [
        m for m in chat_messages
        if m.sender_id != request.user.id and m.message_type != "system"
    ]
    unread = [m for m in incoming if previous_read is None or m.created_at > previous_read]
    first_unread_id = unread[0].id if unread else None
    unread_count = len(unread)

    # Mark incoming as read.
    already_read = set(
        MessageRead.objects.filter(user=request.user, message__conversation=conversation)
        .values_list("message_id", flat=True)
    )
    to_mark = [m for m in incoming if m.id not in already_read]
    if to_mark:
        MessageRead.objects.bulk_create(
            [MessageRead(message=m, user=request.user) for m in to_mark],
            ignore_conflicts=True,
        )
        broadcast_read(conversation.pk, request.user.id, to_mark[-1].id)

    participant.last_read_at = timezone.now()
    participant.save(update_fields=["last_read_at"])

    return render(request, "chat.html", {
        "conversation": conversation,
        "is_group": True,
        "other_user": None,
        "other_presence": None,
        "other_online": False,
        "participant": participant,
        "participant_count": conversation.participants.count(),
        "is_admin": participant.is_admin,
        "ledger": ledger,
        "chat_messages": chat_messages,
        "current_user": request.user,
        "first_unread_id": first_unread_id,
        "unread_count": unread_count,
        "read_by_others": set(),  # no read ticks in groups
    })


@login_required
def group_add_member(request, conversation_id):
    conversation = get_object_or_404(
        Conversation, pk=conversation_id, conversation_type=Conversation.ConversationType.GROUP,
    )
    get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user, is_admin=True)

    if request.method == "POST":
        username = request.POST.get("username", "").strip()

        if not username:
            messages.error(request, "Username is required.")
            return redirect("group_add_member", conversation_id=conversation.pk)

        user_to_add = get_object_or_404(User, username__iexact=username, is_active=True)

        if user_to_add == request.user:
            messages.error(request, "You're already in this group.")
            return redirect("group_add_member", conversation_id=conversation.pk)

        _, created = ConversationParticipant.objects.get_or_create(conversation=conversation, user=user_to_add)

        if created:
            messages.success(request, f"@{user_to_add.username} added to the group.")
        else:
            messages.info(request, f"@{user_to_add.username} is already in this group.")

        return redirect("group_chat", conversation_id=conversation.pk)

    query = request.GET.get("q", "").strip()
    existing_user_ids = ConversationParticipant.objects.filter(conversation=conversation).values_list("user_id", flat=True)

    contacts_qs = (
        Contact.objects.filter(owner=request.user)
        .exclude(contact_user_id__in=existing_user_ids)
        .select_related("contact_user").order_by("contact_user__username")
    )

    if query:
        contacts_qs = contacts_qs.filter(
            Q(contact_user__username__icontains=query)
            | Q(contact_user__first_name__icontains=query)
            | Q(contact_user__last_name__icontains=query)
            | Q(nickname__icontains=query)
        )

    return render(request, "group_add_member.html", {
        "conversation": conversation, "contacts": contacts_qs, "query": query,
    })


@login_required
def group_profile(request, conversation_id):
    conversation = get_object_or_404(
        Conversation, pk=conversation_id,
        conversation_type=Conversation.ConversationType.GROUP,
        participants__user=request.user,
    )
    participant = get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user)

    participants = (
        ConversationParticipant.objects.filter(conversation=conversation)
        .select_related("user").order_by("-is_admin", "joined_at")
    )

    return render(request, "group_profile.html", {
        "conversation": conversation,
        "participant": participant,
        "participants": participants,
        "is_admin": participant.is_admin,
        "ledger": GroupLedger.objects.filter(conversation=conversation).first(),
    })


@login_required
@require_POST
def group_contribute(request, conversation_id):
    """Personal wallet -> group's shared balance (both rows locked)."""
    conversation = get_object_or_404(
        Conversation, pk=conversation_id,
        conversation_type=Conversation.ConversationType.GROUP,
        participants__user=request.user,
    )
    ledger = get_object_or_404(GroupLedger, conversation=conversation)

    amount = parse_amount(request.POST.get("amount"))
    if amount is None:
        messages.error(request, "Enter a valid contribution amount.")
        return redirect("group_chat", conversation_id=conversation.pk)

    wallet_obj = get_or_create_wallet(request.user, ledger.currency)

    with transaction.atomic():
        # Lock order: ledger, then wallet (same as group_withdraw), so the two can never deadlock.
        locked_ledger = GroupLedger.objects.select_for_update().get(pk=ledger.pk)
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_wallet.balance < amount:
            messages.error(request, "Insufficient Pocket balance.")
            return redirect("group_chat", conversation_id=conversation.pk)

        balance_before = locked_wallet.balance
        locked_wallet.balance -= amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        locked_ledger.balance += amount
        locked_ledger.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=request.user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.GROUP_TRANSFER,
            amount=amount, currency=locked_ledger.currency,
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description=f"Contribution to {conversation.name or 'group'}",
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Group contribution",
        )

        GroupLedgerEntry.objects.create(
            ledger=locked_ledger, user=request.user,
            entry_type=GroupLedgerEntry.EntryType.CONTRIBUTION, amount=amount,
            description=f"@{request.user.username} contributed",
        )

        message = Message.objects.create(
            conversation=conversation, sender=request.user,
            message_type=Message.MessageType.PAYMENT,
            content=f"{locked_ledger.currency.symbol}{amount:,.2f} contributed to the group",
            transaction=txn,
        )
        push_message(message)

        conversation.updated_at = timezone.now()
        conversation.save(update_fields=["updated_at"])

    return redirect("group_chat", conversation_id=conversation.pk)


@login_required
@require_POST
def group_withdraw(request, conversation_id):
    """Admin only: group balance -> admin's wallet, minus the group's withdrawal fee."""
    conversation = get_object_or_404(
        Conversation, pk=conversation_id,
        conversation_type=Conversation.ConversationType.GROUP,
        participants__user=request.user,
    )
    get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user, is_admin=True)
    ledger = get_object_or_404(GroupLedger, conversation=conversation)
    if ledger.approvals_required > 1:
        messages.error(request, "This group needs more than one admin to approve withdrawals. Use the Pheral app.")
        return redirect("group_chat", conversation_id=conversation.pk)

    amount = parse_amount(request.POST.get("amount"))
    if amount is None:
        messages.error(request, "Enter a valid withdrawal amount.")
        return redirect("group_chat", conversation_id=conversation.pk)

    wallet_obj = get_or_create_wallet(request.user, ledger.currency)

    with transaction.atomic():
        locked_ledger = GroupLedger.objects.select_for_update().get(pk=ledger.pk)
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_ledger.balance < amount:
            messages.error(request, "Insufficient group balance.")
            return redirect("group_chat", conversation_id=conversation.pk)

        fee = min(locked_ledger.withdrawal_fee, amount)
        net_amount = amount - fee

        locked_ledger.balance -= amount
        locked_ledger.save(update_fields=["balance", "updated_at"])

        wallet_before = locked_wallet.balance
        locked_wallet.balance += net_amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            recipient=request.user, recipient_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.GROUP_TRANSFER,
            amount=max(net_amount, Decimal("0.01")), fee=fee, currency=locked_ledger.currency,
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description=f"Withdrawal from {conversation.name or 'group'}",
        )

        if net_amount > 0:
            LedgerEntry.objects.create(
                transaction=txn, wallet=locked_wallet,
                entry_type=LedgerEntry.EntryType.CREDIT, amount=net_amount,
                balance_before=wallet_before, balance_after=locked_wallet.balance,
                description="Group withdrawal",
            )

        GroupLedgerEntry.objects.create(
            ledger=locked_ledger, user=request.user,
            entry_type=GroupLedgerEntry.EntryType.WITHDRAWAL, amount=amount,
            description=f"@{request.user.username} withdrew",
        )

        if fee > 0:
            GroupLedgerEntry.objects.create(
                ledger=locked_ledger, user=request.user,
                entry_type=GroupLedgerEntry.EntryType.FEE, amount=fee,
                description="Withdrawal fee",
            )

        message = Message.objects.create(
            conversation=conversation, sender=request.user,
            message_type=Message.MessageType.PAYMENT,
            content=f"{locked_ledger.currency.symbol}{net_amount:,.2f} withdrawn from the group",
            transaction=txn,
        )
        push_message(message)

        conversation.updated_at = timezone.now()
        conversation.save(update_fields=["updated_at"])

    return redirect("group_chat", conversation_id=conversation.pk)


@login_required
@require_POST
def group_toggle_admin(request, conversation_id, username):
    """Promote/demote a member. A group can never be left without an admin."""
    conversation = get_object_or_404(
        Conversation, pk=conversation_id, conversation_type=Conversation.ConversationType.GROUP,
    )
    get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user, is_admin=True)

    target = get_object_or_404(
        ConversationParticipant, conversation=conversation, user__username__iexact=username,
    )

    if target.is_admin:
        remaining_admins = (
            ConversationParticipant.objects.filter(conversation=conversation, is_admin=True)
            .exclude(pk=target.pk).count()
        )
        if remaining_admins == 0:
            messages.error(request, "A group needs at least one admin.")
            return redirect("group_profile", conversation_id=conversation.pk)

    target.is_admin = not target.is_admin
    target.save(update_fields=["is_admin"])

    messages.success(
        request,
        f"@{target.user.username} is {'now an admin' if target.is_admin else 'no longer an admin'}.",
    )
    return redirect("group_profile", conversation_id=conversation.pk)


@login_required
@require_POST
def group_remove_member(request, conversation_id, username):
    conversation = get_object_or_404(
        Conversation, pk=conversation_id, conversation_type=Conversation.ConversationType.GROUP,
    )
    get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user, is_admin=True)

    target = get_object_or_404(
        ConversationParticipant, conversation=conversation, user__username__iexact=username,
    )

    if target.user_id == request.user.id:
        messages.error(request, 'Use "Leave group" to remove yourself.')
        return redirect("group_profile", conversation_id=conversation.pk)

    target_username = target.user.username
    target.delete()

    messages.success(request, f"@{target_username} was removed from the group.")
    return redirect("group_profile", conversation_id=conversation.pk)


@login_required
@require_POST
def group_leave(request, conversation_id):
    conversation = get_object_or_404(
        Conversation, pk=conversation_id, conversation_type=Conversation.ConversationType.GROUP,
    )
    participant = get_object_or_404(ConversationParticipant, conversation=conversation, user=request.user)

    if participant.is_admin:
        remaining_admins = (
            ConversationParticipant.objects.filter(conversation=conversation, is_admin=True)
            .exclude(pk=participant.pk).count()
        )
        if remaining_admins == 0:
            other_member = (
                ConversationParticipant.objects.filter(conversation=conversation)
                .exclude(pk=participant.pk).order_by("joined_at").first()
            )
            if other_member:
                other_member.is_admin = True
                other_member.save(update_fields=["is_admin"])

    participant.delete()
    messages.success(request, "You left the group.")
    return redirect("chat_list")


# ============================================================
# CONTACTS / SEARCH
# ============================================================

MAX_SYNC_CONTACTS = 2000


@login_required
def contacts(request):
    query = request.GET.get("q", "").strip()

    contacts_qs = (
        Contact.objects.filter(owner=request.user)
        .select_related("contact_user").order_by("contact_user__username")
    )

    if query:
        contacts_qs = contacts_qs.filter(
            Q(contact_user__username__icontains=query)
            | Q(contact_user__first_name__icontains=query)
            | Q(contact_user__last_name__icontains=query)
            | Q(nickname__icontains=query)
            | Q(phone_number__icontains=query)
        )

    return render(request, "contacts.html", {"contacts": contacts_qs, "query": query})


@login_required
@require_POST
def add_contact(request, username):
    contact_user = get_object_or_404(User, username=username, is_active=True)

    if contact_user == request.user:
        messages.error(request, "You cannot add yourself to your contacts.")
        return redirect("contacts")

    Contact.objects.get_or_create(
        owner=request.user, contact_user=contact_user,
        defaults={"phone_number": contact_user.phone_number or ""},
    )

    messages.success(request, f"@{contact_user.username} added to contacts.")
    return redirect("contacts")


@login_required
@require_POST
def sync_contacts(request):
    """
    Match device contacts against registered users.
    Body: {"contacts": [{"name": "Zoe", "phone": "08012345678"}]}
    """
    try:
        payload = json.loads(request.body or "{}")
    except ValueError:
        return JsonResponse({"success": False, "error": "Invalid contact data."}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"success": False, "error": "Invalid contact data."}, status=400)

    incoming = payload.get("contacts", [])

    if not isinstance(incoming, list):
        return JsonResponse({"success": False, "error": "Contacts must be a list."}, status=400)

    if len(incoming) > MAX_SYNC_CONTACTS:
        return JsonResponse({"success": False, "error": f"Too many contacts (max {MAX_SYNC_CONTACTS})."}, status=400)

    region = region_for_user(request.user)

    device = {}  # normalized phone -> name (first wins)
    invalid_count = 0

    for item in incoming:
        if not isinstance(item, dict):
            continue

        name = str(item.get("name", "")).strip()[:100]
        phone = normalize_phone_number(str(item.get("phone", "")), region)

        if not phone:
            invalid_count += 1
            continue

        device.setdefault(phone, name)

    users_by_phone = {
        u.phone_number: u
        for u in User.objects.filter(phone_number__in=device.keys(), is_active=True).exclude(pk=request.user.pk)
    }

    existing = {
        c.contact_user_id: c
        for c in Contact.objects.filter(
            owner=request.user, contact_user_id__in=[u.pk for u in users_by_phone.values()],
        )
    }

    to_create, to_update, matched = [], [], []

    for phone, user in users_by_phone.items():
        name = device[phone]
        contact = existing.get(user.pk)

        if contact is None:
            contact = Contact(owner=request.user, contact_user=user, phone_number=phone, nickname=name)
            to_create.append(contact)
        elif name and not contact.nickname:
            contact.nickname = name
            to_update.append(contact)

        matched.append({
            "id": user.id,
            "username": user.username,
            "name": user.get_full_name() or user.username,
            "nickname": contact.nickname or name,
        })

    with transaction.atomic():
        Contact.objects.bulk_create(to_create, ignore_conflicts=True)
        if to_update:
            Contact.objects.bulk_update(to_update, ["nickname"])

    not_on_pheral = [{"name": n, "phone": p} for p, n in device.items() if p not in users_by_phone]

    return JsonResponse({
        "success": True,
        "matched": matched,
        "not_on_pheral": not_on_pheral,
        "matched_count": len(matched),
        "not_on_pheral_count": len(not_on_pheral),
        "invalid_count": invalid_count,
    })


@login_required
def search(request):
    query = request.GET.get("q", "").strip()
    users = User.objects.none()

    if query:
        users = (
            User.objects.filter(is_active=True)
            .filter(
                Q(username__icontains=query) | Q(first_name__icontains=query)
                | Q(last_name__icontains=query) | Q(phone_number__icontains=query)
            ).exclude(pk=request.user.pk).order_by("username")[:50]
        )

    return render(request, "search.html", {"query": query, "users": users})


@login_required
def user_lookup(request):
    query = request.GET.get("q", "").strip()
    results = []

    if query:
        matches = (
            User.objects.filter(is_active=True)
            .filter(
                Q(username__icontains=query) | Q(phone_number__icontains=query)
                | Q(first_name__icontains=query) | Q(last_name__icontains=query)
            ).exclude(pk=request.user.pk).order_by("username")[:20]
        )
        results = [
            {
                "username": u.username,
                "display_name": u.display_name,
                "phone_number": u.phone_number,
                "avatar": u.avatar.url if u.avatar else "",
            }
            for u in matches
        ]

    return JsonResponse({"results": results})


@login_required
def mark_message_read(request, message_id):
    message = get_object_or_404(Message, pk=message_id, conversation__participants__user=request.user)
    MessageRead.objects.get_or_create(message=message, user=request.user)
    return JsonResponse({"success": True})


# ============================================================
# PAY A PHERAL USER
# ============================================================

@login_required
def pay_user(request, username):
    recipient = get_object_or_404(User, username__iexact=username, is_active=True)

    if recipient == request.user:
        messages.error(request, "You cannot pay yourself.")
        return redirect("profile_user", username=recipient.username)

    currencies = list(Currency.objects.filter(is_active=True).order_by("code"))
    if not currencies:
        messages.error(request, "No active currency is configured.")
        return redirect("profile_user", username=recipient.username)

    default = get_default_currency(request.user)
    currency = default if default and default.is_active else currencies[0]

    def page(selected=None):
        return render(request, "pay.html", {
            "recipient": recipient,
            "currency": selected or currency,
            "currencies": currencies,
            "wallet_data": wallet_snapshot(request.user, currencies),
        })

    if request.method != "POST":
        return page()

    currency_code = (request.POST.get("currency") or "").strip().upper()
    selected = next((c for c in currencies if c.code.upper() == currency_code), None)
    if not selected:
        messages.error(request, "Please select a valid currency.")
        return page()

    amount = parse_amount(request.POST.get("amount"))
    if amount is None:
        messages.error(request, "Enter a valid payment amount.")
        return page(selected)

    description = request.POST.get("description", "").strip()[:255]

    get_or_create_wallet_token(request.user)

    try:
        _, conversation = send_wallet_payment(request.user, recipient, selected, amount, description)
    except InsufficientBalance:
        messages.error(request, "Insufficient Pocket balance.")
        return page(selected)

    return redirect("chat", conversation_id=conversation.pk)


@login_required
def global_pay(request):
    currencies = Currency.objects.filter(is_active=True).order_by("code")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        recipient = User.objects.filter(username__iexact=username, is_active=True).first()

        if not recipient:
            messages.error(request, "Pheral user not found.")
            return render(request, "global_pay.html", {"currencies": currencies})

        return redirect("pay_user", username=recipient.username)

    return render(request, "global_pay.html", {"currencies": currencies})


@login_required
def currency_converter(request):
    """Renders the page only. fx_quote() prices, fx_convert() executes a priced quote."""
    currencies = list(Currency.objects.filter(is_active=True).order_by("code"))
    return render(request, "currency_converter.html", {
        "wallet_data": wallet_snapshot(request.user, currencies),
    })


@login_required
@require_POST
def fx_quote(request):
    """
    Price a conversion between two of the user's own wallets and hold it for
    FX_QUOTE_TTL_SECONDS. Nothing moves yet. The quote is kept server-side under
    an opaque token, so the browser can't alter the numbers before confirming.
    """
    from_code = (request.POST.get("from") or "").strip().upper()
    to_code = (request.POST.get("to") or "").strip().upper()
    amount = parse_amount(request.POST.get("amount"))

    if not from_code or not to_code:
        return JsonResponse({"success": False, "error": "Select both currencies."}, status=400)

    if from_code == to_code:
        return JsonResponse({"success": False, "error": "Choose two different currencies."}, status=400)

    if amount is None:
        return JsonResponse({"success": False, "error": "Enter a valid amount."}, status=400)

    source = Currency.objects.filter(code__iexact=from_code, is_active=True).first()
    target = Currency.objects.filter(code__iexact=to_code, is_active=True).first()

    if not source or not target:
        return JsonResponse({"success": False, "error": "Select valid currencies."}, status=400)

    wallet_obj = get_or_create_wallet(request.user, source)
    if wallet_obj.balance < amount:
        return JsonResponse({"success": False, "error": "That is more than your available balance."}, status=400)

    try:
        receive_amount, margin_amount = build_fx_quote(request.user, source, target, amount)
    except ValueError as exc:
        if str(exc) == "too_small":
            return JsonResponse({"success": False, "error": "That amount is too small to convert."}, status=400)
        return JsonResponse({"success": False, "error": "No exchange rate is available for that pair."}, status=400)

    token = uuid.uuid4().hex
    cache.set(f"fx_quote:{token}", {
        "user_id": request.user.pk,
        "source_id": source.pk,
        "target_id": target.pk,
        "amount": str(amount),
        "receive": str(receive_amount),
        "margin": str(margin_amount),
    }, FX_QUOTE_TTL_SECONDS)

    rate = (receive_amount / amount) if amount else Decimal("0")

    return JsonResponse({
        "success": True,
        "quote": token,
        "from": source.code,
        "to": target.code,
        "pay": float(amount),
        "receive": float(receive_amount),
        "rate": float(rate),
        "expires_in": FX_QUOTE_TTL_SECONDS,
    })


@login_required
@require_POST
def fx_convert(request):
    """
    Execute a quote from fx_quote(). The quote is consumed on first use; a
    resubmit of the same token returns the original result instead of converting twice.
    """
    token = (request.POST.get("quote") or "").strip()
    if not token:
        return JsonResponse({"success": False, "error": "Missing quote."}, status=400)

    cache_key = f"fx_quote:{token}"
    done_key = f"fx_quote_done:{token}"

    quote = cache.get(cache_key)

    if quote is None:
        done = cache.get(done_key)
        if done and done.get("user_id") == request.user.pk:
            return JsonResponse({"success": True, "already_done": True, **done["result"]})
        return JsonResponse({
            "success": False, "expired": True,
            "error": "That rate expired. Tap Get rate to refresh it.",
        }, status=400)

    # Consume immediately so a concurrent request can't reuse it.
    cache.delete(cache_key)

    if quote["user_id"] != request.user.pk:
        return JsonResponse({
            "success": False, "expired": True,
            "error": "That rate expired. Tap Get rate to refresh it.",
        }, status=400)

    source = Currency.objects.filter(pk=quote["source_id"], is_active=True).first()
    target = Currency.objects.filter(pk=quote["target_id"], is_active=True).first()

    if not source or not target:
        return JsonResponse({"success": False, "error": "That rate is no longer available."}, status=400)

    amount = Decimal(quote["amount"])
    receive_amount = Decimal(quote["receive"])
    margin_amount = Decimal(quote["margin"])

    try:
        execute_fx_conversion(request.user, source, target, amount, receive_amount, margin_amount)
    except InsufficientBalance:
        return JsonResponse({"success": False, "error": f"Insufficient {source.code} wallet balance."}, status=400)

    source_wallet = get_or_create_wallet(request.user, source)
    target_wallet = get_or_create_wallet(request.user, target)

    result = {
        "from": source.code,
        "to": target.code,
        "sent": float(amount),
        "received": float(receive_amount),
        "source_balance": float(source_wallet.balance),
        "target_balance": float(target_wallet.balance),
    }

    cache.set(done_key, {"user_id": request.user.pk, "result": result}, 300)

    return JsonResponse({"success": True, **result})


@login_required
def receipt_detail(request, reference):
    receipt = get_object_or_404(
        Receipt.objects.select_related("transaction", "payer", "recipient", "currency"),
        reference=reference,
    )

    if receipt.payer != request.user and receipt.recipient != request.user:
        raise Http404

    return render(request, "receipt.html", {"receipt": receipt})


# ============================================================
# WALLET
# ============================================================

@login_required
def wallet(request):
    wallets = (
        Wallet.objects.filter(user=request.user, is_active=True)
        .select_related("currency").order_by("currency__code")
    )

    transactions = (
        PheralTransaction.objects.filter(Q(sender=request.user) | Q(recipient=request.user))
        .select_related("sender", "recipient", "currency").order_by("-created_at")[:50]
    )

    return render(request, "wallet.html", {
        "wallets": wallets,
        "transactions": transactions,
        "wallet_token": get_or_create_wallet_token(request.user),
    })


# ============================================================
# TOP-UP (Flutterwave Inline)
# ============================================================

def _complete_top_up(pheral_transaction):
    """
    Idempotently credit a pending top-up. Safe from the webhook, the callback and
    verify_top_up in any order: only the first call that finds it PENDING moves money.
    """
    with transaction.atomic():
        locked_txn = PheralTransaction.objects.select_for_update().get(pk=pheral_transaction.pk)

        if locked_txn.status != PheralTransaction.Status.PENDING:
            return locked_txn

        wallet_obj = Wallet.objects.select_for_update().get(pk=locked_txn.sender_wallet_id)

        balance_before = wallet_obj.balance
        wallet_obj.balance += locked_txn.amount
        wallet_obj.save(update_fields=["balance", "updated_at"])

        locked_txn.status = PheralTransaction.Status.COMPLETED
        locked_txn.completed_at = timezone.now()
        locked_txn.save(update_fields=["status", "completed_at"])

        LedgerEntry.objects.create(
            transaction=locked_txn, wallet=wallet_obj,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=locked_txn.amount,
            balance_before=balance_before, balance_after=wallet_obj.balance,
            description="Wallet top-up via Flutterwave",
        )

        if locked_txn.fee and locked_txn.fee > 0:
            RevenueRecord.objects.create(
                user_id=locked_txn.sender_id, revenue_type=RevenueRecord.RevenueType.PAYMENT_FEE,
                amount=locked_txn.fee, currency_id=locked_txn.currency_id,
                transaction=locked_txn, description="Top-up fee (before the Flutterwave charge)",
            )

        return locked_txn


def _fail_top_up(pheral_transaction):
    with transaction.atomic():
        locked_txn = PheralTransaction.objects.select_for_update().get(pk=pheral_transaction.pk)
        if locked_txn.status == PheralTransaction.Status.PENDING:
            locked_txn.status = PheralTransaction.Status.FAILED
            locked_txn.completed_at = timezone.now()
            locked_txn.save(update_fields=["status", "completed_at"])
        return locked_txn


def _verify_flutterwave_transaction(pheral_transaction, transaction_id):
    """Ask Flutterwave whether this charge really succeeded; credit the wallet if so."""
    try:
        response = requests.get(
            f"{FLW_API}/transactions/{transaction_id}/verify",
            headers={"Authorization": f"Bearer {settings.FLW_SECRET_KEY}", "Content-Type": "application/json"},
            timeout=15,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return False

    if data.get("status") != "success":
        return False

    verified = data.get("data") or {}

    try:
        paid_amount = Decimal(str(verified.get("amount", "0")))
    except InvalidOperation:
        return False

    if (
        verified.get("status") == "successful"
        and verified.get("tx_ref") == pheral_transaction.reference
        and verified.get("currency") == pheral_transaction.currency.code
        and paid_amount >= pheral_transaction.amount + (pheral_transaction.fee or Decimal("0.00"))
    ):
        _complete_top_up(pheral_transaction)
        return True

    return False


@login_required
def top_up(request):
    """Renders the page only; payment starts via AJAX (init_top_up) so checkout opens as a modal."""
    currencies = list(Currency.objects.filter(is_active=True).order_by("code"))

    if not currencies:
        messages.error(request, "No wallet currencies are configured.")
        return redirect("wallet")

    default = get_default_currency(request.user)
    currency = default if default and default.is_active else currencies[0]

    return render(request, "top_up.html", {
        "currency": currency,
        "currencies": currencies,
        "wallet_data": wallet_snapshot(request.user, currencies),
        "default_phone": request.user.phone_number,
    })


@login_required
@require_POST
def init_top_up(request):
    """Creates the PENDING transaction and returns only what the browser needs (public key, never the secret)."""
    currencies = list(Currency.objects.filter(is_active=True).order_by("code"))

    amount = parse_amount(request.POST.get("amount"))
    currency_code = (request.POST.get("currency") or "").strip().upper()
    selected = next((c for c in currencies if c.code.upper() == currency_code), None)

    if amount is None:
        return JsonResponse({"success": False, "error": "Enter a valid top-up amount."}, status=400)

    if not selected:
        return JsonResponse({"success": False, "error": "Please select a valid currency."}, status=400)

    if not getattr(settings, "FLW_PUBLIC_KEY", ""):
        return JsonResponse({"success": False, "error": "Payments are not configured yet."}, status=400)

    wallet_obj = get_or_create_wallet(request.user, selected)

    txn = PheralTransaction.objects.create(
        sender=request.user, sender_wallet=wallet_obj,
        transaction_type=PheralTransaction.TransactionType.TOP_UP,
        amount=amount, currency=selected, status=PheralTransaction.Status.PENDING,
        description="Wallet top-up",
    )

    return JsonResponse({
        "success": True,
        "public_key": settings.FLW_PUBLIC_KEY,
        "tx_ref": txn.reference,
        "amount": float(amount),
        "currency": selected.code,
        "customer_email": request.user.email or f"{request.user.username}@pheral.app",
        "customer_name": request.user.get_full_name() or request.user.username,
        "redirect_url": request.build_absolute_uri(reverse("top_up_callback")),
    })


@login_required
@require_POST
def verify_top_up(request):
    """Called when the inline modal closes. Verifies and returns JSON so the page updates in place."""
    tx_ref = request.POST.get("tx_ref", "").strip()
    transaction_id = request.POST.get("transaction_id", "").strip()
    flw_status = request.POST.get("status", "").strip()

    if not tx_ref:
        return JsonResponse({"success": False, "error": "Missing payment reference."}, status=400)

    txn = PheralTransaction.objects.select_related("sender_wallet__currency").filter(
        reference=tx_ref, sender=request.user,
        transaction_type=PheralTransaction.TransactionType.TOP_UP,
    ).first()

    if not txn:
        return JsonResponse({"success": False, "error": "Transaction not found."}, status=404)

    if txn.status == PheralTransaction.Status.COMPLETED:
        return JsonResponse({
            "success": True, "already_completed": True,
            "balance": float(txn.sender_wallet.balance), "currency": txn.sender_wallet.currency.code,
        })

    if flw_status != "successful" or not transaction_id:
        _fail_top_up(txn)
        return JsonResponse({"success": False, "error": "Payment was not successful."})

    if not _verify_flutterwave_transaction(txn, transaction_id):
        return JsonResponse({
            "success": False,
            "error": "We couldn't verify this payment yet. It may still be processing.",
            "pending": True,
        })

    txn.refresh_from_db()
    wallet_obj = Wallet.objects.select_related("currency").get(pk=txn.sender_wallet_id)

    return JsonResponse({
        "success": True,
        "balance": float(wallet_obj.balance),
        "currency": wallet_obj.currency.code,
        "reference": txn.reference,
    })


@login_required
def top_up_callback(request):
    """Browser redirect target after checkout. The webhook stays the source of truth."""
    tx_ref = request.GET.get("tx_ref")
    transaction_id = request.GET.get("transaction_id")
    flw_status = request.GET.get("status")

    if not tx_ref:
        messages.error(request, "Missing payment reference.")
        return redirect("wallet")

    txn = get_object_or_404(
        PheralTransaction, reference=tx_ref, sender=request.user,
        transaction_type=PheralTransaction.TransactionType.TOP_UP,
    )

    if txn.status == PheralTransaction.Status.COMPLETED:
        messages.success(request, "Top-up successful.")
        return redirect("wallet")

    if flw_status == "cancelled":
        _fail_top_up(txn)
        messages.error(request, "Payment was cancelled.")
        return redirect("wallet")

    if flw_status != "successful" or not transaction_id:
        messages.error(request, "We couldn't verify this payment yet. It may still be processing.")
        return redirect("wallet")

    if _verify_flutterwave_transaction(txn, transaction_id):
        messages.success(request, "Top-up successful.")
    else:
        # Never mark FAILED on an unverifiable answer: the webhook may still credit it.
        messages.error(request, "We couldn't verify this payment yet. It may still be processing.")

    return redirect("wallet")


# ============================================================
# FLUTTERWAVE HELPERS
# ============================================================

def _flw_headers():
    return {
        "Authorization": f"Bearer {settings.FLW_SECRET_KEY}",
        "Content-Type": "application/json",
    }


def flw_proxies():
    """Static-IP proxy for calls Flutterwave requires from a whitelisted IP. None = go direct."""
    url = getattr(settings, "FLW_PROXY_URL", "")
    return {"http": url, "https": url} if url else None


def _fee_tiers():
    """WITHDRAWAL_FEE_TIERS as [(up_to, fee), ...] with the no-limit tier (0) last."""
    raw = str(getattr(settings, "WITHDRAWAL_FEE_TIERS", "") or "")
    tiers = []
    for part in raw.split(","):
        try:
            up, fee = part.split(":")
            tiers.append((Decimal(up.strip() or "0"), Decimal(fee.strip())))
        except (ValueError, InvalidOperation):
            continue
    finite = sorted(t for t in tiers if t[0] > 0)
    unlimited = [t for t in tiers if t[0] == 0]
    return finite + unlimited[:1]


def get_withdrawal_fee(amount=None):
    """
    Fee in NGN charged on top of a bank withdrawal. A flat WITHDRAWAL_FEE above 0 wins; otherwise the
    WITHDRAWAL_FEE_TIERS tier for `amount`. With no amount it returns the smallest fee (for old screens).
    """
    flat = Decimal(str(getattr(settings, "WITHDRAWAL_FEE", "0") or "0"))
    if flat > 0:
        return flat.quantize(Decimal("0.01"))
    tiers = _fee_tiers()
    if not tiers:
        return Decimal("0.00")
    if amount is None:
        return tiers[0][1].quantize(Decimal("0.01"))
    amount = Decimal(str(amount))
    for up_to, fee in tiers:
        if up_to == 0 or amount <= up_to:
            return fee.quantize(Decimal("0.01"))
    return tiers[-1][1].quantize(Decimal("0.01"))


def _percent_fee(amount, percent, cap, minimum, currency=None):
    """percent of amount, rounded UP to a whole unit, at least `minimum`, at most `cap` (cap is for NGN only)."""
    import math
    try:
        pct = Decimal(str(percent or "0"))
        amount = Decimal(str(amount))
        if pct <= 0 or amount <= 0:
            return Decimal("0.00")
        fee = Decimal(math.ceil(amount * pct / Decimal("100")))
        fee = max(fee, Decimal(str(minimum or "0")))
        cap_d = Decimal(str(cap or "0"))
        if cap_d > 0 and (currency is None or str(getattr(currency, "code", "NGN")).upper() == "NGN"):
            fee = min(fee, cap_d)
        return fee.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal("0.00")


def get_topup_fee(amount, currency=None):
    """What the user pays on top when adding money by card or bank page."""
    return _percent_fee(amount, getattr(settings, "TOPUP_FEE_PERCENT", "0"), getattr(settings, "TOPUP_FEE_CAP", "0"),
                        getattr(settings, "TOPUP_FEE_MIN", "0"), currency)


def get_group_fee(amount, currency=None):
    """What a member pays on top when paying into a group. Naira only; the group still gets the full amount."""
    if currency is not None and str(getattr(currency, "code", "")).upper() != "NGN":
        return Decimal("0.00")
    return _percent_fee(amount, getattr(settings, "GROUP_FEE_PERCENT", "0"), getattr(settings, "GROUP_FEE_CAP", "0"),
                        getattr(settings, "GROUP_FEE_MIN", "0"), currency)


def get_deposit_fee(amount, currency=None):
    """What is taken out of money sent to the user's Pheral account number. Never more than half of it."""
    fee = _percent_fee(amount, getattr(settings, "DEPOSIT_FEE_PERCENT", "0"), getattr(settings, "DEPOSIT_FEE_CAP", "0"),
                       getattr(settings, "DEPOSIT_FEE_MIN", "0"), currency)
    return min(fee, (Decimal(str(amount)) / 2).quantize(Decimal("0.01")))


def fee_config():
    """Everything the app needs to show fees before the user commits. The server stays the judge."""
    tiers = [{"up_to": (str(u) if u > 0 else None), "fee": str(f)} for u, f in _fee_tiers()]
    return {
        "topup": {"percent": str(getattr(settings, "TOPUP_FEE_PERCENT", "0")), "cap": str(getattr(settings, "TOPUP_FEE_CAP", "0")),
                  "min": str(getattr(settings, "TOPUP_FEE_MIN", "0"))},
        "deposit": {"percent": str(getattr(settings, "DEPOSIT_FEE_PERCENT", "0")), "cap": str(getattr(settings, "DEPOSIT_FEE_CAP", "0")),
                    "min": str(getattr(settings, "DEPOSIT_FEE_MIN", "0"))},
        "withdrawal": {"flat": str(getattr(settings, "WITHDRAWAL_FEE", "0")), "tiers": tiers},
        "group": {"percent": str(getattr(settings, "GROUP_FEE_PERCENT", "0")), "cap": str(getattr(settings, "GROUP_FEE_CAP", "0")),
                  "min": str(getattr(settings, "GROUP_FEE_MIN", "0"))},
    }


def get_nigerian_banks():
    """Nigerian bank list from Flutterwave, cached for 24 hours."""
    banks = cache.get("flw_banks_ng")
    if banks is not None:
        return banks

    banks = []
    try:
        response = requests.get(f"{FLW_API}/banks/NG", headers=_flw_headers(), timeout=15)
        body = response.json()
        if body.get("status") == "success":
            banks = body.get("data") or []
        else:
            logger.warning("Flutterwave bank list refused: HTTP %s %s", response.status_code, str(body.get("message"))[:200])
    except (requests.RequestException, ValueError):
        logger.warning("Could not fetch Flutterwave bank list", exc_info=True)

    if banks:
        cache.set("flw_banks_ng", banks, 60 * 60 * 24)

    return banks


# ============================================================
# BANK ACCOUNTS
# ============================================================

@login_required
def bank_accounts(request):
    accounts = BankAccount.objects.filter(user=request.user, is_active=True).order_by("-created_at")
    return render(request, "bank_accounts.html", {"accounts": accounts})


def _flw_resolve_account(account_number, bank_code):
    """
    Ask Flutterwave who owns this account. Returns (account_name, error_message),
    exactly one set. The ONLY place this call is made, so a name is never trusted
    from anywhere but Flutterwave itself.
    """
    if not settings.FLW_SECRET_KEY:
        return None, "Bank verification is not configured yet."

    if len(account_number) != 10 or not account_number.isdigit():
        return None, "Enter a valid 10-digit Nigerian bank account number."

    try:
        response = requests.post(
            f"{FLW_API}/accounts/resolve",
            json={"account_number": account_number, "account_bank": bank_code},
            headers=_flw_headers(), timeout=15,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return None, "We couldn't verify that bank account. Please try again."

    account_name = (data.get("data") or {}).get("account_name", "").strip()

    if data.get("status") != "success" or not account_name:
        return None, "We couldn't verify that bank account. Check the details and try again."

    return account_name, None


def get_or_create_verified_bank_account(user, account_number, bank_code, bank_name_hint=""):
    """
    Resolve account_number+bank_code with Flutterwave and save (or refresh) a
    BankAccount carrying the verified name. Used by the "add bank account" form
    and by transfer()'s inline "new account" path.
    Returns (bank_account, error_message), exactly one set.
    """
    account_name, error = _flw_resolve_account(account_number, bank_code)
    if error:
        return None, error

    bank_account, created = BankAccount.objects.get_or_create(
        user=user, account_number=account_number, bank_code=bank_code,
        defaults={"account_name": account_name, "bank_name": bank_name_hint or bank_code, "is_active": True},
    )

    if not created:
        bank_account.account_name = account_name
        bank_account.bank_name = bank_name_hint or bank_account.bank_name
        bank_account.is_active = True
        bank_account.save(update_fields=["account_name", "bank_name", "is_active"])

    return bank_account, None


@login_required
def resolve_bank_account(request):
    """AJAX: who owns this account number? The user sees the real name, never types it."""
    account_number = request.GET.get("account_number", "").strip()
    bank_code = request.GET.get("bank_code", "").strip()

    if not account_number or not bank_code:
        return JsonResponse({"success": False, "error": "Missing details."}, status=400)

    account_name, error = _flw_resolve_account(account_number, bank_code)
    if error:
        return JsonResponse({"success": False, "error": error}, status=400)

    return JsonResponse({"success": True, "account_name": account_name})


@login_required
@require_POST
def add_bank_account(request):
    """Verify a Nigerian account with Flutterwave and save it. The name always comes from the bank."""
    account_number = (request.POST.get("account_number") or "").strip()
    bank_code = (request.POST.get("bank_code") or "").strip()
    bank_name = (request.POST.get("bank_name") or "").strip()

    back = "transfer" if request.POST.get("next") == "transfer" else "withdraw"

    if not account_number or not bank_code:
        messages.error(request, "Enter an account number and select a bank.")
        return redirect(back)

    bank_account, error = get_or_create_verified_bank_account(request.user, account_number, bank_code, bank_name)
    if error:
        messages.error(request, error)
        return redirect(back)

    messages.success(request, f"Bank account verified: {bank_account.account_name}.")
    return redirect(back)


# ============================================================
# BANK TRANSFERS / WITHDRAWALS (Flutterwave Transfers)
#
# withdraw() and transfer(destination="bank") share ONE code path:
# initiate_bank_transfer(). Lifecycle:
#   debit wallet (amount + fee) + PENDING txn
#     -> POST /transfers
#          definite rejection   -> settle_withdrawal(..., "FAILED")  = refund
#          timeout / 5xx / junk -> stay PENDING (never refund on "unknown")
#          accepted             -> store transfer id, stay PENDING
#     -> webhook `transfer.completed` or the sync endpoint calls
#        settle_withdrawal() which completes or refunds exactly once.
# ============================================================

PENDING_TRANSFER_MESSAGE = (
    "We couldn't confirm your transfer yet. It is being checked and your balance "
    "will be refunded automatically if it fails."
)


def _status_label(status):
    if status == PheralTransaction.Status.COMPLETED:
        return "completed"
    if status == PheralTransaction.Status.FAILED:
        return "failed"
    return "pending"


def settle_withdrawal(reference, flw_status, transfer_id=""):
    """
    The only place a bank transfer leaves PENDING. Idempotent; safe to call from
    the view, the sync endpoint and the webhook in any order, any number of times.
    Returns "completed" / "failed" / "pending", or None if unknown.
    """
    flw_status = (flw_status or "").upper()

    if flw_status not in ("SUCCESSFUL", "FAILED"):
        return "pending"  # NEW / PENDING / anything else: still in flight

    lookup = Q()
    if reference:
        lookup |= Q(reference=reference)
    if transfer_id:
        lookup |= Q(external_reference=str(transfer_id))
    if not lookup:
        return None

    with transaction.atomic():
        txn = (
            PheralTransaction.objects.select_for_update()
            .filter(lookup, transaction_type=PheralTransaction.TransactionType.WITHDRAWAL)
            .first()
        )

        if txn is None:
            return None

        if txn.status != PheralTransaction.Status.PENDING:
            return _status_label(txn.status)

        txn.external_reference = str(transfer_id or txn.external_reference or "")
        txn.completed_at = timezone.now()

        if flw_status == "SUCCESSFUL":
            txn.status = PheralTransaction.Status.COMPLETED
            txn.save(update_fields=["status", "completed_at", "external_reference"])

            if txn.fee and txn.fee > 0:  # the fee is only earned once the transfer succeeds
                RevenueRecord.objects.create(
                    user_id=txn.sender_id,
                    revenue_type=RevenueRecord.RevenueType.WITHDRAWAL_FEE,
                    amount=txn.fee, currency_id=txn.currency_id,
                    transaction=txn, description="Withdrawal fee",
                )
            return "completed"

        # FAILED: give back amount + fee
        wallet_obj = Wallet.objects.select_for_update().get(pk=txn.sender_wallet_id)
        refund_total = txn.amount + (txn.fee or Decimal("0.00"))
        balance_before = wallet_obj.balance
        wallet_obj.balance += refund_total
        wallet_obj.save(update_fields=["balance", "updated_at"])

        txn.status = PheralTransaction.Status.FAILED
        txn.save(update_fields=["status", "completed_at", "external_reference"])

        LedgerEntry.objects.create(
            transaction=txn, wallet=wallet_obj,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=refund_total,
            balance_before=balance_before, balance_after=wallet_obj.balance,
            description="Transfer failed, refunded",
        )
        return "failed"


def initiate_bank_transfer(user, bank_account, amount, currency, description):
    """
    Debit + create PENDING txn + submit to Flutterwave.
    Returns (level, message); level is "success", "warning" or "error".
    """
    fee = get_withdrawal_fee(amount)
    total = amount + fee
    wallet_obj = get_or_create_wallet(user, currency)

    with transaction.atomic():
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_wallet.balance < total:
            note = f" (including the {currency.symbol}{fee:,.2f} fee)" if fee > 0 else ""
            return "error", f"Insufficient Pocket balance. You need {currency.symbol}{total:,.2f}{note}."

        reference = generate_reference()
        # Sandbox only: e.g. FLW_SANDBOX_REFERENCE_SUFFIX = "_PMCKDU_1" makes test transfers succeed.
        reference += getattr(settings, "FLW_SANDBOX_REFERENCE_SUFFIX", "")

        balance_before = locked_wallet.balance
        locked_wallet.balance -= total
        locked_wallet.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            reference=reference,
            sender=user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.WITHDRAWAL,
            amount=amount, fee=fee, currency=currency,
            status=PheralTransaction.Status.PENDING,
            description=description,
            metadata={
                "bank_name": bank_account.bank_name,
                "bank_code": bank_account.bank_code,
                "account_last4": bank_account.account_number[-4:],
                "account_name": bank_account.account_name,
            },
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=total,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Bank transfer (pending)",
        )

    # ---- Money is now held. Talk to Flutterwave OUTSIDE the DB lock. ----
    try:
        response = requests.post(
            f"{FLW_API}/transfers",
            json={
                "account_bank": bank_account.bank_code,
                "account_number": bank_account.account_number,
                "amount": float(amount),
                "currency": currency.code.upper(),
                "narration": "Pheral wallet transfer",
                "reference": txn.reference,
                "beneficiary_name": bank_account.account_name,
            },
            headers=_flw_headers(),
            proxies=flw_proxies(),
            timeout=20,
        )
    except requests.RequestException:
        logger.exception("Flutterwave transfer request failed (outcome unknown): %s", txn.reference)
        return "warning", PENDING_TRANSFER_MESSAGE

    if response.status_code >= 500:
        logger.error("Flutterwave transfer HTTP %s (outcome unknown): %s", response.status_code, txn.reference)
        return "warning", PENDING_TRANSFER_MESSAGE

    try:
        data = response.json()
    except ValueError:
        logger.error("Flutterwave transfer returned non-JSON (outcome unknown): %s", txn.reference)
        return "warning", PENDING_TRANSFER_MESSAGE

    logger.info(
        "Flutterwave transfer ref=%s http=%s status=%s message=%s",
        txn.reference, response.status_code, data.get("status"), data.get("message"),
    )

    # ---- Definite "no": refund now. ----
    if data.get("status") != "success":
        provider_message = data.get("message") or "no reason given"
        logger.warning("Flutterwave REJECTED transfer %s: %s", txn.reference, provider_message)
        settle_withdrawal(txn.reference, "FAILED")

        message = "Transfer could not be started. Your balance has been refunded."
        if settings.DEBUG:
            # Common causes: server IP not whitelisted, low Flutterwave balance, wrong bank code.
            message += f" (Flutterwave said: {provider_message})"
        return "error", message

    # ---- Accepted / queued. Keep the transfer id; the webhook or sync settles it. ----
    transfer_data = data.get("data") or {}

    PheralTransaction.objects.filter(
        pk=txn.pk, status=PheralTransaction.Status.PENDING,
    ).update(external_reference=str(transfer_data.get("id") or ""))

    settle_withdrawal(txn.reference, transfer_data.get("status"), transfer_data.get("id"))

    return "success", "Transfer initiated. It may take a few minutes."


def _bank_page_context(user):
    currency = get_default_currency()  # no user: NGN, the only currency bank transfers support
    return {
        "accounts": BankAccount.objects.filter(user=user, is_active=True).order_by("-created_at"),
        "fee": get_withdrawal_fee(),
        "wallet": get_or_create_wallet(user, currency) if currency else None,
        "currency": currency,
        "banks": get_nigerian_banks() if settings.FLW_SECRET_KEY else [],
    }


def _bank_transfer_preconditions(request, context):
    """Shared checks. Returns a redirect response when the request can't proceed, else None."""
    if not context["currency"] or not context["wallet"]:
        messages.error(request, "No withdrawal currency is configured.")
        return redirect("wallet")

    if not settings.FLW_SECRET_KEY:
        messages.error(request, "Bank transfers are not configured yet.")
        return redirect("wallet")

    if context["currency"].code.upper() != "NGN":
        messages.error(request, "Nigerian bank transfers are currently available in NGN only.")
        return redirect("wallet")

    return None


@login_required
def withdraw(request):
    context = _bank_page_context(request.user)

    if request.method != "POST":
        return render(request, "withdraw.html", context)

    blocked = _bank_transfer_preconditions(request, context)
    if blocked:
        return blocked

    amount = parse_amount(request.POST.get("amount"))
    if amount is None:
        messages.error(request, "Enter a valid withdrawal amount.")
        return render(request, "withdraw.html", context)

    bank_account = context["accounts"].filter(pk=request.POST.get("bank_account")).first()
    if not bank_account:
        messages.error(request, "Select a valid bank account.")
        return render(request, "withdraw.html", context)

    level, message = initiate_bank_transfer(
        request.user, bank_account, amount, context["currency"],
        description=f"Withdrawal to {bank_account.bank_name}",
    )
    getattr(messages, level)(request, message)

    if level == "error":
        return render(request, "withdraw.html", _bank_page_context(request.user))

    return redirect("wallet")


@login_required
def transfer(request):
    """One screen, two destinations: another Pheral user (instant) or a bank account (async)."""
    context = _bank_page_context(request.user)

    if request.method != "POST":
        return render(request, "transfer.html", context)

    destination = request.POST.get("destination", "").strip()  # "pheral" | "bank"
    amount = parse_amount(request.POST.get("amount"))
    currency = context["currency"]

    if amount is None:
        messages.error(request, "Enter a valid amount.")
        return render(request, "transfer.html", context)

    if not currency or not context["wallet"]:
        messages.error(request, "No wallet currency is configured.")
        return redirect("wallet")

    # ---------------- Pheral user ----------------
    if destination == "pheral":
        username = request.POST.get("recipient_username", "").strip().lstrip("@")
        description = request.POST.get("description", "").strip()[:255]
        recipient = User.objects.filter(username__iexact=username, is_active=True).first()

        if not recipient:
            messages.error(request, "That Pheral user could not be found.")
            return render(request, "transfer.html", context)

        if recipient == request.user:
            messages.error(request, "You cannot send money to yourself.")
            return render(request, "transfer.html", context)

        try:
            _, conversation = send_wallet_payment(request.user, recipient, currency, amount, description)
        except InsufficientBalance:
            messages.error(request, "Insufficient Pocket balance.")
            return render(request, "transfer.html", context)

        messages.success(request, f"{currency.symbol}{amount:,.2f} sent to @{recipient.username}.")
        return redirect("chat", conversation_id=conversation.pk)

    # ---------------- Bank account ----------------
    if destination == "bank":
        blocked = _bank_transfer_preconditions(request, context)
        if blocked:
            return blocked

        # A saved account (radio button) wins. Otherwise a typed account number +
        # bank is resolved and saved, so a first-time recipient needs no separate
        # "Add bank account" trip. The name is always re-verified with Flutterwave.
        bank_account = context["accounts"].filter(pk=request.POST.get("bank_account")).first()

        if not bank_account:
            new_account_number = (request.POST.get("new_account_number") or "").strip()
            new_bank_code = (request.POST.get("new_bank_code") or "").strip()
            new_bank_name = (request.POST.get("new_bank_name") or "").strip()

            if new_account_number and new_bank_code:
                bank_account, error = get_or_create_verified_bank_account(
                    request.user, new_account_number, new_bank_code, new_bank_name,
                )
                if error:
                    messages.error(request, error)
                    return render(request, "transfer.html", context)

        if not bank_account:
            messages.error(request, "Select a saved account, or enter an account number and bank.")
            return render(request, "transfer.html", context)

        level, message = initiate_bank_transfer(
            request.user, bank_account, amount, currency,
            description=f"Transfer to {bank_account.bank_name}",
        )
        getattr(messages, level)(request, message)

        if level == "error":
            return render(request, "transfer.html", _bank_page_context(request.user))

        return redirect("wallet")

    messages.error(request, "Select where you'd like to send money.")
    return render(request, "transfer.html", context)


def _fetch_transfer(txn):
    """Look the transfer up on Flutterwave. Dict or None; may raise requests/ValueError errors."""
    if txn.external_reference:
        response = requests.get(
            f"{FLW_API}/transfers/{txn.external_reference}", headers=_flw_headers(), timeout=15,
        )
        data = response.json().get("data")
        if isinstance(data, dict):
            return data

    response = requests.get(
        f"{FLW_API}/transfers", params={"reference": txn.reference}, headers=_flw_headers(), timeout=15,
    )
    data = response.json().get("data")

    if isinstance(data, list):
        return next((t for t in data if t.get("reference") == txn.reference), None)
    return data if isinstance(data, dict) else None


@login_required
@require_POST
def sync_withdrawal_status(request, reference):
    """Polled from the wallet page while a transfer is pending."""
    txn = PheralTransaction.objects.filter(
        sender=request.user, reference=reference,
        transaction_type=PheralTransaction.TransactionType.WITHDRAWAL,
    ).first()

    if not txn:
        return JsonResponse({"status": "error", "message": "Transfer not found."}, status=404)

    if txn.status != PheralTransaction.Status.PENDING:
        return JsonResponse({"status": "success", "transaction_status": _status_label(txn.status)})

    if not settings.FLW_SECRET_KEY:
        return JsonResponse({"status": "error", "message": "Flutterwave is not configured."}, status=500)

    try:
        flw_transfer = _fetch_transfer(txn)
    except (requests.RequestException, ValueError):
        logger.exception("Could not sync transfer %s", reference)
        return JsonResponse({"status": "error", "message": "Could not contact Flutterwave."}, status=502)

    # Not visible on Flutterwave (yet): never refund on absence.
    if not flw_transfer:
        return JsonResponse({"status": "success", "transaction_status": "pending"})

    result = settle_withdrawal(reference, flw_transfer.get("status"), flw_transfer.get("id"))

    return JsonResponse({
        "status": "success",
        "transaction_status": result or "pending",
        "flutterwave_status": (flw_transfer.get("status") or "").upper(),
    })


# ============================================================
# FLUTTERWAVE WEBHOOK
# Dashboard: Settings > Webhooks. Set the URL to /flutterwave/webhook/ and a
# "secret hash"; put the same value in settings.FLW_WEBHOOK_HASH.
# ============================================================

def _valid_webhook_signature(request):
    secret = getattr(settings, "FLW_WEBHOOK_HASH", "")
    if not secret:
        logger.error("FLW_WEBHOOK_HASH is not set; rejecting webhook")
        return False

    # Legacy: header carries the secret hash itself.
    legacy = request.headers.get("verif-hash")
    if legacy and hmac.compare_digest(legacy, secret):
        return True

    # Newer: base64(HMAC-SHA256(body, secret hash)).
    signature = request.headers.get("flutterwave-signature")
    if signature:
        digest = base64.b64encode(
            hmac.new(secret.encode(), request.body, hashlib.sha256).digest()
        ).decode()
        return hmac.compare_digest(signature, digest)

    return False


def _credit_virtual_account_deposit(data):
    """
    Money sent to a user's permanent virtual account arrives as a charge.completed
    event whose tx_ref is not one of our top-up references. We re-verify with
    Flutterwave, match the account, and credit exactly once (keyed on Flutterwave's
    transaction id). Test in the Flutterwave sandbox before relying on it.
    """
    flw_id = data.get("id")
    if not flw_id or data.get("status") != "successful":
        return False

    try:
        response = requests.get(
            f"{FLW_API}/transactions/{flw_id}/verify", headers=_flw_headers(), timeout=15,
        )
        body = response.json()
    except (requests.RequestException, ValueError):
        return False

    verified = body.get("data") or {}
    if body.get("status") != "success" or verified.get("status") != "successful":
        return False

    tx_ref = verified.get("tx_ref") or ""
    account = (
        VirtualAccount.objects.select_related("wallet__currency")
        .filter(is_active=True)
        .filter(Q(flw_reference=tx_ref) | Q(order_ref=tx_ref))
        .first()
    ) if tx_ref else None

    if not account:
        logger.warning("Virtual account deposit %s matches no account (tx_ref=%s)", flw_id, tx_ref)
        return False

    try:
        amount = Decimal(str(verified.get("amount", "0"))).quantize(Decimal("0.01"))
    except InvalidOperation:
        return False

    wallet_currency = account.wallet.currency
    if amount <= 0 or verified.get("currency") != wallet_currency.code:
        logger.warning("Virtual account deposit %s rejected: %s %s", flw_id, amount, verified.get("currency"))
        return False

    gross = amount
    fee = get_deposit_fee(gross, wallet_currency)
    amount = gross - fee          # what lands in the wallet

    with transaction.atomic():
        locked_wallet = Wallet.objects.select_for_update().get(pk=account.wallet_id)

        # The wallet lock serialises concurrent deliveries, so this check is race-free.
        if PheralTransaction.objects.filter(
            transaction_type=PheralTransaction.TransactionType.TOP_UP,
            external_reference=f"flw:{flw_id}",
        ).exists():
            return True

        # A deposit that would take the Pocket over its limit is NOT credited. We record it as a held
        # (pending) deposit so nothing is lost; staff release it from the admin once the user is
        # verified or has made room. The webhook is idempotent on external_reference, so a retry is safe.
        room = room_in_pocket(account.user, wallet_currency)
        if room is not None and amount > room:
            PheralTransaction.objects.create(
                sender=account.user, sender_wallet=locked_wallet,
                transaction_type=PheralTransaction.TransactionType.TOP_UP,
                amount=amount, fee=fee, currency=wallet_currency,
                status=PheralTransaction.Status.PENDING,
                description="Deposit held: over Pocket limit", external_reference=f"flw:{flw_id}",
                metadata={"gross": str(gross), "held": True, "reason": "pocket_limit"},
            )
            Notification.objects.create(
                user=account.user, notification_type=Notification.NotificationType.PAYMENT,
                title="Deposit on hold",
                body=(f"{wallet_currency.symbol}{gross:,.2f} arrived, but it is over your Pocket limit. "
                      "We are holding it safely. Contact support to have it released."),
            )
            logger.warning("Deposit %s held: %s over Pocket limit for user %s", flw_id, amount, account.user_id)
            return True

        balance_before = locked_wallet.balance
        locked_wallet.balance += amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=account.user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.TOP_UP,
            amount=amount, fee=fee, currency=wallet_currency,
            status=PheralTransaction.Status.COMPLETED, completed_at=timezone.now(),
            description="Deposit to virtual account", external_reference=f"flw:{flw_id}",
            metadata={"gross": str(gross)},
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Virtual account deposit",
        )

        Notification.objects.create(
            user=account.user, notification_type=Notification.NotificationType.PAYMENT,
            title="Deposit received",
            body=(f"{wallet_currency.symbol}{amount:,.2f} was added to your Pocket "
                  f"({wallet_currency.symbol}{gross:,.2f} sent, {wallet_currency.symbol}{fee:,.2f} fee)."
                  if fee > 0 else f"{wallet_currency.symbol}{amount:,.2f} was added to your Pocket."),
        )

        if fee > 0:
            RevenueRecord.objects.create(
                user=account.user, revenue_type=RevenueRecord.RevenueType.PAYMENT_FEE,
                amount=fee, currency=wallet_currency, transaction=txn,
                description="Deposit fee (before the Flutterwave charge)",
            )

    return True


@csrf_exempt
@require_POST
def flutterwave_webhook(request):
    if not _valid_webhook_signature(request):
        return HttpResponseForbidden()

    try:
        payload = json.loads(request.body)
    except ValueError:
        return HttpResponse(status=400)

    event = payload.get("event") or payload.get("type") or ""
    data = payload.get("data") or {}

    try:
        if event == "transfer.completed":
            settle_withdrawal(data.get("reference"), data.get("status"), data.get("id"))

        elif event == "charge.completed" and str(data.get("tx_ref") or "").startswith("AD"):
            from .ads import handle_flutterwave_charge
            handle_flutterwave_charge(data)

        elif event == "charge.completed":
            txn = PheralTransaction.objects.filter(
                reference=data.get("tx_ref"),
                transaction_type=PheralTransaction.TransactionType.TOP_UP,
            ).select_related("currency").first()

            if txn:
                if data.get("status") == "successful" and data.get("id"):
                    _verify_flutterwave_transaction(txn, data["id"])
                elif data.get("status") == "failed":
                    _fail_top_up(txn)
            else:
                _credit_virtual_account_deposit(data)
    except Exception:
        # Non-2xx makes Flutterwave retry, which is what we want for a transient failure.
        logger.exception("Webhook processing failed: event=%s", event)
        return HttpResponse(status=500)

    return HttpResponse(status=200)


# ============================================================
# AIRTIME / DATA
# ============================================================

BILL_OK = "ok"            # Flutterwave accepted the payment
BILL_FAILED = "failed"    # Flutterwave answered and said no: safe to refund
BILL_UNKNOWN = "unknown"  # no usable answer: the payment may have gone through


def _local_phone_format(phone_number):
    """Flutterwave NG billers expect 08012345678, not +2348012345678."""
    digits = "".join(ch for ch in str(phone_number) if ch.isdigit())
    if digits.startswith("234") and len(digits) == 13:
        return "0" + digits[3:]
    return digits


def _bill_currency():
    """Bills are Naira-only: no silent fallback to another currency."""
    return Currency.objects.filter(code__iexact="NGN", is_active=True).first()


def _ng_bill_phone(raw):
    normalized = normalize_phone_number(raw, "NG")
    if not normalized.startswith("+234"):
        return None
    return _local_phone_format(normalized)


def _debit_wallet_for_bill(user, amount, currency, transaction_type, description, metadata):
    """Debit + PENDING txn BEFORE calling Flutterwave (same pattern as bank transfers)."""
    wallet_obj = get_or_create_wallet(user, currency)

    with transaction.atomic():
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_wallet.balance < amount:
            return None, "Insufficient Pocket balance."

        balance_before = locked_wallet.balance
        locked_wallet.balance -= amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        txn = PheralTransaction.objects.create(
            sender=user, sender_wallet=locked_wallet,
            transaction_type=transaction_type,
            amount=amount, currency=currency,
            status=PheralTransaction.Status.PENDING,
            description=description[:255], metadata=metadata,
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description=description[:255],
        )

    return txn, None


def _refund_failed_bill(pheral_transaction):
    with transaction.atomic():
        locked_txn = PheralTransaction.objects.select_for_update().get(pk=pheral_transaction.pk)
        if locked_txn.status != PheralTransaction.Status.PENDING:
            return locked_txn

        locked_wallet = Wallet.objects.select_for_update().get(pk=locked_txn.sender_wallet_id)
        balance_before = locked_wallet.balance
        locked_wallet.balance += locked_txn.amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        locked_txn.status = PheralTransaction.Status.FAILED
        locked_txn.completed_at = timezone.now()
        locked_txn.save(update_fields=["status", "completed_at"])

        LedgerEntry.objects.create(
            transaction=locked_txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.CREDIT, amount=locked_txn.amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Purchase failed, refunded",
        )
        return locked_txn


def _complete_bill(pheral_transaction, external_reference):
    """Idempotent: only a PENDING bill is completed."""
    with transaction.atomic():
        locked_txn = PheralTransaction.objects.select_for_update().get(pk=pheral_transaction.pk)
        if locked_txn.status != PheralTransaction.Status.PENDING:
            return locked_txn

        locked_txn.status = PheralTransaction.Status.COMPLETED
        locked_txn.external_reference = external_reference
        locked_txn.completed_at = timezone.now()
        locked_txn.save(update_fields=["status", "external_reference", "completed_at"])
        return locked_txn


def _call_flutterwave_bill(*, biller_code, item_code, customer_phone, amount, reference):
    """
    Send an airtime/data payment. Returns (outcome, flw_reference).
    BILL_UNKNOWN (timeout / 5xx / junk) leaves the txn PENDING: refunding then
    could hand the customer free airtime if Flutterwave did pay.
    """
    try:
        response = requests.post(
            f"{FLW_API}/billers/{biller_code}/items/{item_code}/payment",
            json={
                "country": "NG",
                "customer_id": customer_phone,
                "amount": float(amount),
                "reference": reference,
            },
            headers=_flw_headers(), proxies=flw_proxies(), timeout=30,
        )
    except requests.RequestException:
        logger.exception("Flutterwave bill call failed to complete (ref %s)", reference)
        return BILL_UNKNOWN, None

    if response.status_code >= 500:
        logger.error("Flutterwave bill call returned %s (ref %s)", response.status_code, reference)
        return BILL_UNKNOWN, None

    try:
        data = response.json()
    except ValueError:
        logger.error("Flutterwave bill call returned non-JSON (ref %s)", reference)
        return BILL_UNKNOWN, None

    if data.get("status") == "success":
        body = data.get("data") or {}
        return BILL_OK, body.get("flw_ref") or body.get("reference") or reference

    logger.warning("Flutterwave rejected bill (ref %s): %s", reference, data.get("message"))
    return BILL_FAILED, None


def fetch_data_plans(network):
    """
    Live data bundle plans + prices from Flutterwave, cached 5 minutes.
    Returns [{name, amount, item_code}] or [] on failure.
    Verify the response shape against the current Flutterwave docs before going live.
    """
    if not settings.FLW_SECRET_KEY or not (network.flutterwave_data_biller or network.flutterwave_data_biller_code):
        return []

    cache_key = f"flw_data_plans:{network.pk}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        response = requests.get(
            f"{FLW_API}/bill-categories",
            params={"country": "NG", "data_bundle": 1},
            headers=_flw_headers(), proxies=flw_proxies(), timeout=25,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return []

    if data.get("status") != "success":
        return []

    want_code = (network.flutterwave_data_biller_code or "").strip().upper()
    want_name = (network.flutterwave_data_biller or "").strip().lower()

    def belongs(item):
        if want_code and str(item.get("biller_code", "")).upper() == want_code:
            return True
        return bool(want_name) and want_name in str(item.get("biller_name", "")).lower()

    plans = [
        {
            "name": item.get("name") or item.get("biller_name", "Data plan"),
            "amount": item.get("amount"),
            "item_code": item.get("item_code") or item.get("biller_code"),
        }
        for item in data.get("data", []) if belongs(item)
    ]
    plans = [p for p in plans if p["amount"] and p["item_code"]]

    if plans:  # never cache a failed lookup
        cache.set(cache_key, plans, 300)

    return plans


def _finish_bill(request, txn, outcome, flw_reference, success_message):
    if outcome == BILL_OK:
        _complete_bill(txn, flw_reference)
        messages.success(request, success_message)
    elif outcome == BILL_FAILED:
        _refund_failed_bill(txn)
        messages.error(request, "Purchase failed. Your wallet has been refunded.")
    else:
        messages.warning(
            request,
            "We're still confirming this purchase. Your balance is on hold until it "
            "settles, so check your transactions before trying again.",
        )
    return redirect("wallet")


@login_required
def airtime_purchase(request):
    currency = _bill_currency()
    wallet_obj = get_or_create_wallet(request.user, currency) if currency else None
    networks = NetworkProvider.objects.filter(is_active=True)
    context = {"networks": networks, "wallet": wallet_obj, "currency": currency}

    if request.method != "POST":
        return render(request, "airtime.html", context)

    def fail(message):
        messages.error(request, message)
        return render(request, "airtime.html", context)

    if not currency:
        return fail("Airtime isn't available right now.")
    if not settings.FLW_SECRET_KEY:
        return fail("Bill payments are not configured yet.")

    network = networks.filter(pk=request.POST.get("network")).first()
    if not network:
        return fail("Select a network.")

    # Needs `flutterwave_airtime_item_code` on NetworkProvider.
    item_code = getattr(network, "flutterwave_airtime_item_code", "")
    if not (network.flutterwave_airtime_biller_code and item_code):
        return fail("Airtime isn't set up for this network yet.")

    phone = _ng_bill_phone(request.POST.get("phone_number", ""))
    if not phone:
        return fail("Airtime is only available for Nigerian phone numbers.")

    amount = parse_amount(request.POST.get("amount"))
    if amount is None:
        return fail("Enter a valid amount.")

    txn, error = _debit_wallet_for_bill(
        request.user, amount, currency, PheralTransaction.TransactionType.AIRTIME,
        description=f"{network.name} airtime - {phone}",
        metadata={"network": network.code, "phone_number": phone},
    )
    if error:
        return fail(error)

    outcome, flw_reference = _call_flutterwave_bill(
        biller_code=network.flutterwave_airtime_biller_code, item_code=item_code,
        customer_phone=phone, amount=amount, reference=txn.reference,
    )

    return _finish_bill(
        request, txn, outcome, flw_reference,
        f"{currency.symbol}{amount:,.2f} airtime sent to {phone}.",
    )


@login_required
def data_purchase(request):
    currency = _bill_currency()
    wallet_obj = get_or_create_wallet(request.user, currency) if currency else None
    networks = NetworkProvider.objects.filter(is_active=True)
    context = {"networks": networks, "wallet": wallet_obj, "currency": currency}

    if request.method != "POST":
        return render(request, "data.html", context)

    def fail(message):
        messages.error(request, message)
        return render(request, "data.html", context)

    if not currency:
        return fail("Data bundles aren't available right now.")
    if not settings.FLW_SECRET_KEY:
        return fail("Bill payments are not configured yet.")

    network = networks.filter(pk=request.POST.get("network")).first()
    if not network:
        return fail("Select a network.")
    if not network.flutterwave_data_biller_code:
        return fail("Data bundles aren't set up for this network yet.")

    phone = _ng_bill_phone(request.POST.get("phone_number", ""))
    if not phone:
        return fail("Data bundles are only available for Nigerian phone numbers.")

    # SECURITY: price and name come from Flutterwave, never from the form.
    # The browser only says WHICH plan (item_code).
    item_code = request.POST.get("item_code", "").strip()
    plan = next((p for p in fetch_data_plans(network) if p["item_code"] == item_code), None)
    if not plan:
        return fail("That data plan is no longer available. Please pick another.")

    amount = parse_amount(plan["amount"])
    if amount is None:
        return fail("That data plan is unavailable right now.")

    txn, error = _debit_wallet_for_bill(
        request.user, amount, currency, PheralTransaction.TransactionType.DATA,
        description=f"{network.name} {plan['name']} - {phone}",
        metadata={"network": network.code, "phone_number": phone, "plan": plan["name"]},
    )
    if error:
        return fail(error)

    outcome, flw_reference = _call_flutterwave_bill(
        biller_code=network.flutterwave_data_biller_code, item_code=item_code,
        customer_phone=phone, amount=amount, reference=txn.reference,
    )

    return _finish_bill(request, txn, outcome, flw_reference, f"{plan['name']} sent to {phone}.")


@login_required
@require_POST
def sync_bill_status(request, reference):
    """
    Settles an airtime/data purchase left PENDING after a timeout / 5xx.
    Flutterwave is asked about OUR reference; we never refund on "not found".
    Verify the status endpoint/fields against the current Flutterwave docs.
    """
    txn = PheralTransaction.objects.filter(
        sender=request.user, reference=reference,
        transaction_type__in=[PheralTransaction.TransactionType.AIRTIME, PheralTransaction.TransactionType.DATA],
    ).first()

    if not txn:
        return JsonResponse({"status": "error", "message": "Purchase not found."}, status=404)

    if txn.status != PheralTransaction.Status.PENDING:
        return JsonResponse({"status": "success", "transaction_status": _status_label(txn.status)})

    try:
        response = requests.get(f"{FLW_API}/bills/{txn.reference}", headers=_flw_headers(), timeout=15)
        data = response.json()
    except (requests.RequestException, ValueError):
        return JsonResponse({"status": "error", "message": "Could not contact Flutterwave."}, status=502)

    body = data.get("data") if isinstance(data.get("data"), dict) else {}
    flw_status = str(body.get("status") or "").lower()

    if data.get("status") == "success" and flw_status in ("successful", "success", "completed"):
        _complete_bill(txn, body.get("flw_ref") or body.get("reference") or txn.reference)
    elif data.get("status") == "success" and flw_status in ("failed", "reversed"):
        _refund_failed_bill(txn)
    # anything else (including "not found"): stay pending

    txn.refresh_from_db()
    return JsonResponse({"status": "success", "transaction_status": _status_label(txn.status)})


@login_required
def data_plans_api(request, network_id):
    network = get_object_or_404(NetworkProvider, pk=network_id, is_active=True)
    return JsonResponse({"plans": fetch_data_plans(network)})


# ============================================================
# VIRTUAL CARDS / VIRTUAL ACCOUNT
# ============================================================

@login_required
def cards_and_accounts(request):
    currency = get_default_currency(request.user)
    usd_currency = Currency.objects.filter(code="USD", is_active=True).first()

    return render(request, "cards_and_accounts.html", {
        "wallet": get_or_create_wallet(request.user, currency) if currency else None,
        "currency": currency,
        "account": VirtualAccount.objects.filter(user=request.user).first(),
        "cards": VirtualCard.objects.filter(user=request.user).order_by("-created_at"),
        "usd_currency": usd_currency,
        "usd_wallet": get_or_create_wallet(request.user, usd_currency) if usd_currency else None,
    })


@login_required
@require_POST
def create_virtual_card(request):
    """
    Issue a USD card funded from the USD wallet. The wallet is debited only after
    Flutterwave confirms creation (single synchronous call, no webhook to fall back on).
    """
    amount = parse_amount(request.POST.get("initial_funding"))
    usd_currency = Currency.objects.filter(code="USD", is_active=True).first()

    if not usd_currency:
        return JsonResponse({"success": False, "error": "USD is not available on your account yet."}, status=400)

    if amount is None or amount < Decimal("2.00"):
        return JsonResponse({"success": False, "error": "Minimum funding to create a card is $2.00."}, status=400)

    if not settings.FLW_SECRET_KEY:
        return JsonResponse({"success": False, "error": "Not configured yet."}, status=400)

    wallet_obj = get_or_create_wallet(request.user, usd_currency)

    with transaction.atomic():
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)

        if locked_wallet.balance < amount:
            return JsonResponse({"success": False, "error": "Insufficient USD balance."})

        try:
            response = requests.post(
                f"{FLW_API}/virtual-cards",
                json={
                    "currency": "USD",
                    "amount": float(amount),
                    "billing_name": request.user.get_full_name() or request.user.username,
                },
                headers=_flw_headers(), timeout=20,
            )
            data = response.json()
        except (requests.RequestException, ValueError):
            return JsonResponse({"success": False, "error": "Could not reach the card issuer. Please try again."}, status=502)

        if data.get("status") != "success":
            return JsonResponse({"success": False, "error": data.get("message", "Could not create card.")})

        card_data = data.get("data") or {}
        expiration = str(card_data.get("expiration", ""))

        balance_before = locked_wallet.balance
        locked_wallet.balance -= amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        card = VirtualCard.objects.create(
            user=request.user, currency=usd_currency,
            flw_card_id=str(card_data.get("id", "")),
            masked_pan=card_data.get("masked_pan", ""),
            expiry_month=expiration.split("/")[0] if expiration else "",
            expiry_year=expiration.split("/")[-1] if expiration else "",
            card_name=card_data.get("name_on_card", ""),
            balance=amount,
        )

        txn = PheralTransaction.objects.create(
            sender=request.user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.CARD_FUNDING,
            amount=amount, currency=usd_currency, status=PheralTransaction.Status.COMPLETED,
            completed_at=timezone.now(), description="Virtual card funding",
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Virtual card creation",
        )

    return JsonResponse({
        "success": True,
        "card": {
            "id": card.id, "masked_pan": card.masked_pan,
            "expiry": f"{card.expiry_month}/{card.expiry_year[-2:]}" if card.expiry_month else "",
            "balance": float(card.balance), "status": card.status,
        },
    })


@login_required
@require_POST
def toggle_card_status(request, card_id):
    card = get_object_or_404(VirtualCard, pk=card_id, user=request.user)

    if card.status == VirtualCard.Status.TERMINATED:
        return JsonResponse({"success": False, "error": "This card has been terminated."}, status=400)

    new_status = VirtualCard.Status.FROZEN if card.status == VirtualCard.Status.ACTIVE else VirtualCard.Status.ACTIVE
    flw_action = "block" if new_status == VirtualCard.Status.FROZEN else "unblock"

    try:
        response = requests.put(
            f"{FLW_API}/virtual-cards/{card.flw_card_id}/status/{flw_action}",
            headers=_flw_headers(), timeout=15,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return JsonResponse({"success": False, "error": "Could not reach the card issuer."}, status=502)

    if data.get("status") != "success":
        return JsonResponse({"success": False, "error": data.get("message", "Could not update card status.")})

    card.status = new_status
    card.save(update_fields=["status"])
    return JsonResponse({"success": True, "status": card.status})


@login_required
@require_POST
def fund_virtual_card(request, card_id):
    card = get_object_or_404(
        VirtualCard.objects.select_related("currency"),
        pk=card_id, user=request.user, status=VirtualCard.Status.ACTIVE,
    )
    amount = parse_amount(request.POST.get("amount"))

    if amount is None:
        return JsonResponse({"success": False, "error": "Enter a valid amount."}, status=400)

    wallet_obj = get_or_create_wallet(request.user, card.currency)

    with transaction.atomic():
        locked_wallet = Wallet.objects.select_for_update().get(pk=wallet_obj.pk)
        locked_card = VirtualCard.objects.select_for_update().get(pk=card.pk)

        if locked_wallet.balance < amount:
            return JsonResponse({"success": False, "error": "Insufficient balance."})

        try:
            response = requests.post(
                f"{FLW_API}/virtual-cards/{card.flw_card_id}/fund",
                json={"amount": float(amount), "debit_currency": card.currency.code},
                headers=_flw_headers(), timeout=20,
            )
            data = response.json()
        except (requests.RequestException, ValueError):
            return JsonResponse({"success": False, "error": "Could not reach the card issuer."}, status=502)

        if data.get("status") != "success":
            return JsonResponse({"success": False, "error": data.get("message", "Funding failed.")})

        balance_before = locked_wallet.balance
        locked_wallet.balance -= amount
        locked_wallet.save(update_fields=["balance", "updated_at"])

        locked_card.balance += amount
        locked_card.save(update_fields=["balance"])

        txn = PheralTransaction.objects.create(
            sender=request.user, sender_wallet=locked_wallet,
            transaction_type=PheralTransaction.TransactionType.CARD_FUNDING,
            amount=amount, currency=card.currency, status=PheralTransaction.Status.COMPLETED,
            completed_at=timezone.now(), description=f"Card funding - {card.masked_pan}",
        )

        LedgerEntry.objects.create(
            transaction=txn, wallet=locked_wallet,
            entry_type=LedgerEntry.EntryType.DEBIT, amount=amount,
            balance_before=balance_before, balance_after=locked_wallet.balance,
            description="Card funding",
        )

    return JsonResponse({
        "success": True,
        "wallet_balance": float(locked_wallet.balance),
        "card_balance": float(locked_card.balance),
    })


@login_required
@require_POST
def reveal_card_details(request, card_id):
    """Full PAN/CVV fetched fresh from Flutterwave each time. Never cached, stored or logged."""
    card = get_object_or_404(VirtualCard, pk=card_id, user=request.user)

    try:
        response = requests.get(
            f"{FLW_API}/virtual-cards/{card.flw_card_id}", headers=_flw_headers(), timeout=15,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return JsonResponse({"success": False, "error": "Could not reach the card issuer."}, status=502)

    if data.get("status") != "success":
        return JsonResponse({"success": False, "error": "Could not retrieve card details."})

    card_data = data.get("data") or {}
    return JsonResponse({
        "success": True,
        "card_pan": card_data.get("card_pan", ""),
        "cvv": card_data.get("cvv", ""),
        "expiration": card_data.get("expiration", ""),
    })


_SANDBOX_VA_MESSAGE = (
    "Flutterwave's test mode reuses one demo account number for every "
    "merchant, so only one Pheral account can hold it at a time in "
    "sandbox. This is a test-mode-only limitation and won't happen "
    "with a live Flutterwave key."
)


def virtual_account_display_name(user):
    """Name shown to a sender's bank app when they look up the account: the person's real
    name (first + last), never the @username. Falls back to the username only if no name is saved."""
    full = " ".join(p for p in [(user.first_name or "").strip(), (user.last_name or "").strip()] if p)
    return full or user.username


@login_required
@require_POST
def create_virtual_account(request):
    """Permanent virtual account via Flutterwave. Nigerian accounts legally require a BVN."""
    bvn = request.POST.get("bvn", "").strip()
    currency = get_default_currency(request.user)

    if not currency:
        return JsonResponse({"success": False, "error": "No wallet currency is configured."}, status=400)

    if VirtualAccount.objects.filter(user=request.user, is_active=True).exists():
        return JsonResponse({"success": False, "error": "You already have a virtual account."}, status=400)

    if currency.code == "NGN" and not (bvn.isdigit() and len(bvn) == 11):
        return JsonResponse({"success": False, "error": "A valid 11-digit BVN is required to create a Nigerian bank account."}, status=400)

    if not settings.FLW_SECRET_KEY:
        return JsonResponse({"success": False, "error": "Not configured yet."}, status=400)

    wallet_obj = get_or_create_wallet(request.user, currency)
    tx_ref = generate_reference(prefix="VA")

    try:
        response = requests.post(
            f"{FLW_API}/virtual-account-numbers",
            json={
                "email": request.user.email or f"{request.user.username}@pheral.app",
                "is_permanent": True,
                "bvn": bvn,
                "tx_ref": tx_ref,
                "phonenumber": request.user.phone_number,
                "firstname": request.user.first_name,
                "lastname": request.user.last_name,
                "narration": f"Pheral - {virtual_account_display_name(request.user)}",
            },
            headers=_flw_headers(), timeout=20,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        return JsonResponse({"success": False, "error": "Could not reach the payment network."}, status=502)

    if data.get("status") != "success":
        return JsonResponse({"success": False, "error": data.get("message", "Could not create account.")})

    va_data = data.get("data") or {}
    account_number = va_data.get("account_number", "")

    # Flutterwave TEST mode hands every merchant the same demo account number, and
    # account_number is (correctly) globally unique here. Explain instead of 500ing.
    if VirtualAccount.objects.filter(account_number=account_number).exclude(user=request.user).exists():
        return JsonResponse({"success": False, "error": _SANDBOX_VA_MESSAGE}, status=409)

    try:
        account = VirtualAccount.objects.create(
            user=request.user, wallet=wallet_obj,
            account_number=account_number,
            bank_name=va_data.get("bank_name", ""),
            account_name=va_data.get("account_name") or f"{request.user.first_name} {request.user.last_name}".strip(),
            flw_reference=va_data.get("flw_ref", tx_ref),
            order_ref=tx_ref,  # deposits arrive tagged with it, see _credit_virtual_account_deposit
        )
    except IntegrityError:
        return JsonResponse({"success": False, "error": _SANDBOX_VA_MESSAGE}, status=409)

    return JsonResponse({
        "success": True,
        "account_number": account.account_number,
        "bank_name": account.bank_name,
        "account_name": account.account_name,
    })


# ============================================================
# STATUS
# ============================================================

@login_required
def status_list(request):
    now = timezone.now()

    active_statuses = (
        Status.objects.filter(is_active=True, expires_at__gt=now)
        .select_related("user").order_by("-created_at")
    )

    groups = {}
    for item in active_statuses:
        groups.setdefault(item.user_id, []).append(item)

    status_groups_list = [
        {
            "user": user_statuses[0].user,
            "latest": user_statuses[0],
            "statuses": user_statuses,
            "count": len(user_statuses),
            "is_owner": user_id == request.user.id,
        }
        for user_id, user_statuses in groups.items()
    ]

    return render(request, "status_list.html", {
        "my_status": next((g for g in status_groups_list if g["is_owner"]), None),
        "other_statuses": [g for g in status_groups_list if not g["is_owner"]],
    })


@login_required
def status_detail(request, status_id):
    now = timezone.now()

    status_obj = get_object_or_404(
        Status.objects.select_related("user"), id=status_id, is_active=True, expires_at__gt=now,
    )

    is_owner = status_obj.user_id == request.user.id

    if not is_owner:
        StatusView.objects.get_or_create(status=status_obj, viewer=request.user)

    user_statuses = list(
        Status.objects.filter(user=status_obj.user, is_active=True, expires_at__gt=now).order_by("created_at")
    )

    current_index = next((i for i, s in enumerate(user_statuses) if s.id == status_obj.id), 0)
    previous_status = user_statuses[current_index - 1] if current_index > 0 else None
    next_status = user_statuses[current_index + 1] if current_index < len(user_statuses) - 1 else None

    other_statuses = (
        Status.objects.filter(is_active=True, expires_at__gt=now)
        .exclude(user=status_obj.user).select_related("user").order_by("user_id", "created_at")
    )

    seen_users = set()
    other_users = []
    for item in other_statuses:
        if item.user_id not in seen_users:
            seen_users.add(item.user_id)
            other_users.append(item)

    viewers = (
        StatusView.objects.filter(status=status_obj).select_related("viewer").order_by("-viewed_at")
        if is_owner else []
    )

    return render(request, "status_detail.html", {
        "status": status_obj,
        "user_statuses": user_statuses,
        "current_index": current_index,
        "previous_status": previous_status,
        "next_status": next_status,
        "next_user_status": other_users[0] if other_users else None,
        "is_owner": is_owner,
        "view_count": StatusView.objects.filter(status=status_obj).count(),
        "viewers": viewers,
    })


@login_required
@require_POST
def reply_to_status(request, status_id):
    """
    Sends a plain direct message to the status owner (the Message model has no
    "replied to a status" reference, so it lands as an ordinary text message).
    """
    status_obj = get_object_or_404(
        Status.objects.select_related("user"), id=status_id, is_active=True, expires_at__gt=timezone.now(),
    )

    if status_obj.user_id == request.user.id:
        return JsonResponse({"success": False, "error": "You can't reply to your own status."}, status=400)

    text = request.POST.get("text", "").strip()
    if not text:
        return JsonResponse({"success": False, "error": "Write something to send."}, status=400)

    conversation = get_or_create_direct_conversation(request.user, status_obj.user)

    message = Message.objects.create(
        conversation=conversation, sender=request.user,
        message_type=Message.MessageType.TEXT, content=text,
    )
    conversation.updated_at = timezone.now()
    conversation.save(update_fields=["updated_at"])
    push_message(message)

    return JsonResponse({"success": True})


@login_required
@require_POST
def delete_status(request, status_id):
    get_object_or_404(Status, id=status_id, user=request.user).delete()
    messages.success(request, "Status deleted.")
    return redirect("status_list")


@login_required
def create_status(request):
    if request.method != "POST":
        return render(request, "create_status.html")

    text = request.POST.get("text", "").strip()
    media = request.FILES.get("media")

    status_type = Status.StatusType.TEXT
    if media:
        content_type = media.content_type or ""
        if content_type.startswith("image/"):
            status_type = Status.StatusType.IMAGE
        elif content_type.startswith("video/"):
            status_type = Status.StatusType.VIDEO

    if not text and not media:
        messages.error(request, "A status needs some text or media.")
        return render(request, "create_status.html")

    Status.objects.create(
        user=request.user, status_type=status_type, text=text, media=media,
        expires_at=timezone.now() + timedelta(hours=24),
    )
    return redirect("status_list")


# ============================================================
# FEED
# ============================================================

@login_required
def feed(request):
    posts = (
        Post.objects.filter(is_deleted=False)
        .select_related("author")
        .prefetch_related("comments__user")
        .annotate(
            is_liked=Exists(PostLike.objects.filter(post=OuterRef("pk"), user=request.user)),
            likes_count=Count("likes", distinct=True),
            comments_count=Count("comments", distinct=True),
        )
        .order_by("-created_at")
    )
    return render(request, "feed.html", {"posts": posts})


@login_required
def create_post(request):
    if request.method != "POST":
        return render(request, "create_post.html")

    content = request.POST.get("content", "").strip()
    media = request.FILES.get("media")

    if not content and not media:
        messages.error(request, "Post cannot be empty.")
        return redirect("feed")

    Post.objects.create(author=request.user, content=content, media=media)
    return redirect("feed")


@login_required
def like_post(request, post_id):
    post = get_object_or_404(Post, pk=post_id, is_deleted=False)

    _, created = PostLike.objects.get_or_create(post=post, user=request.user)
    if not created:
        PostLike.objects.filter(post=post, user=request.user).delete()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"liked": created, "likes": post.likes.count()})

    return redirect(request.META.get("HTTP_REFERER", "/"))


@login_required
def comment_post(request, post_id):
    post = get_object_or_404(Post, pk=post_id, is_deleted=False)

    if request.method == "POST":
        content = request.POST.get("content", "").strip()
        if content:
            PostComment.objects.create(post=post, user=request.user, content=content)

    return redirect(request.META.get("HTTP_REFERER", "/"))


# ============================================================
# HIRE
#
# A HireRequest connects an "offer" between a job's employer and a worker.
# Either side can start it:
#   - the employer sends a request to someone (requester == employer), or
#   - a worker applies to an open job (requester == worker == the applicant).
# Whichever side did NOT start it must accept or decline: see _hire_responder().
#
# Accepting auto-declines every other pending request on that job and moves the
# job to IN_PROGRESS (one hire per job, matching HirePayment's one-to-one link).
# Payment happens only in complete_hire_request().
#
# GIGS (location + instant accept): a job carries a state/city and/or a remote flag.
# It is pushed live to people in that state (and to everyone, if remote). The first
# person to tap Accept wins (row lock), the job moves to IN_PROGRESS, both sides get
# a chat, and every other feed removes the card live.
# ============================================================

HIRE_JOBS_PER_PAGE = 24


def _hire_responder(hire_request):
    """Whoever did NOT send this request is the one who must accept/decline it."""
    if hire_request.requester_id == hire_request.worker_id:
        return hire_request.job.employer
    return hire_request.worker


HIRE_REQUIRE_FUNDS = getattr(settings, "HIRE_REQUIRE_FUNDS", True)


def _display(user):
    return getattr(user, "display_name", None) or user.get_full_name() or user.username


def _wallet_balance(user, currency):
    """Balance without creating a wallet row as a side effect."""
    wallet_row = Wallet.objects.filter(user=user, currency=currency).first()
    return wallet_row.balance if wallet_row else Decimal("0.00")


def _open_jobs_for(user):
    return (
        HireJob.objects.filter(status=HireJob.Status.OPEN)
        .exclude(employer=user)
        .select_related("employer", "currency")
    )


def _annotate_proximity(qs, user):
    """
    proximity: 0 = same city, 1 = same state, 2 = remote, 3 = elsewhere.
    The sort key for the feed (then newest first).
    """
    city = (getattr(user, "home_city", "") or "").strip()
    state = getattr(user, "home_state", "") or ""

    whens = []
    if city:
        city_match = Q(loc_city__iexact=city)
        if state:
            city_match &= Q(loc_state=state) | Q(loc_state="")
        whens.append(When(city_match, then=Value(0)))
    if state:
        whens.append(When(loc_state=state, then=Value(1)))
    whens.append(When(is_remote=True, then=Value(2)))

    return qs.annotate(proximity=Case(*whens, default=Value(3), output_field=IntegerField()))


@login_required
def hire(request):
    """The live gig board: jobs near you first, then remote, then everything else."""
    user = request.user
    scope = request.GET.get("scope", "for-you")
    if scope not in ("for-you", "near", "remote"):
        scope = "for-you"

    base_qs = _open_jobs_for(user)
    qs = _annotate_proximity(base_qs, user)
    if scope == "near":
        qs = qs.filter(proximity__lte=1)
    elif scope == "remote":
        qs = qs.filter(is_remote=True)
    qs = qs.order_by("proximity", "-created_at")

    page_obj = Paginator(qs, HIRE_JOBS_PER_PAGE).get_page(request.GET.get("page"))

    jobs_data = []
    for job in page_obj.object_list:
        card = serialize_job(job)
        card["proximity"] = job.proximity
        jobs_data.append(card)

    near_count = _annotate_proximity(base_qs, user).filter(proximity__lte=1).count()
    recent_count = base_qs.filter(created_at__gte=timezone.now() - timedelta(days=7)).count()

    active_jobs = []
    for job in (
        HireJob.objects.filter(status=HireJob.Status.IN_PROGRESS)
        .filter(Q(employer=user) | Q(accepted_by=user))
        .select_related("employer", "accepted_by", "currency")
        .order_by("-accepted_at", "-updated_at")[:5]
    ):
        as_employer = job.employer_id == user.pk
        other = job.accepted_by if as_employer else job.employer
        active_jobs.append({
            "id": job.pk, "title": job.title, "role": "employer" if as_employer else "worker",
            "other": _display(other) if other else "",
            "budget": f"{job.currency.symbol}{job.budget:,.2f}",
            "url": reverse("hire_job_detail", args=[job.pk]),
        })

    my_open_jobs = [
        {"id": j.pk, "title": j.title, "budget": f"{j.currency.symbol}{j.budget:,.2f}",
         "url": reverse("hire_job_detail", args=[j.pk])}
        for j in HireJob.objects.filter(employer=user, status=HireJob.Status.OPEN)
        .select_related("currency").order_by("-created_at")[:5]
    ]

    my_state = getattr(user, "home_state", "") or ""
    my_city = getattr(user, "home_city", "") or ""
    label = ", ".join(part for part in (my_city, state_label(my_state) if my_state else "") if part)

    return render(request, "hire.html", {
        "jobs_data": jobs_data,
        "gig_config": {
            "me": user.pk, "state": my_state, "city": my_city,
            "scope": scope, "page": page_obj.number,
        },
        "page_obj": page_obj,
        "scope": scope,
        "open_count": base_qs.count(),
        "near_count": near_count,
        "recent_count": recent_count,
        "my_state": my_state,
        "my_city": my_city,
        "my_location_label": label,
        "states": STATE_CHOICES,
        "cities": CITY_SUGGESTIONS,
        "active_jobs": active_jobs,
        "my_open_jobs": my_open_jobs,
    })


@login_required
@require_POST
def set_my_location(request):
    """Saves the user's home state/city (used to rank the gig feed). Returns JSON."""
    city = request.POST.get("city", "").strip()[:60].title()
    raw_state = request.POST.get("state", "").strip()

    state = normalize_state(raw_state) if raw_state else guess_state(city)

    if raw_state and not state:
        return JsonResponse({"ok": False, "error": "Choose a state from the list."}, status=400)
    if not state:
        message = "We couldn't tell which state that city is in. Please pick your state." if city else "Choose your state."
        return JsonResponse({"ok": False, "error": message}, status=400)

    request.user.home_state = state
    request.user.home_city = city
    request.user.save(update_fields=["home_state", "home_city"])

    return JsonResponse({"ok": True, "state": state, "label": state_label(state), "city": city})


@login_required
def create_hire_job(request):
    """Post a job. It goes live to people in its state (and everywhere, if remote)."""
    user = request.user
    currencies = list(Currency.objects.filter(is_active=True).order_by("code"))
    for currency in currencies:
        currency.my_balance = _wallet_balance(user, currency)

    default_currency = get_default_currency(user)
    form = {
        "title": "", "description": "", "budget": "",
        "currency": str(default_currency.pk) if default_currency else "",
        "state": getattr(user, "home_state", "") or "",
        "city": getattr(user, "home_city", "") or "",
        "is_remote": False,
    }

    def page(error=None):
        if error:
            messages.error(request, error)
        return render(request, "create_hire_job.html", {
            "currencies": currencies, "form": form,
            "states": STATE_CHOICES, "cities": CITY_SUGGESTIONS,
            "balances": {str(c.pk): {"code": c.code, "symbol": c.symbol, "balance": str(c.my_balance)} for c in currencies},
        })

    if request.method != "POST":
        return page()

    form.update({
        "title": request.POST.get("title", "").strip()[:150],
        "description": request.POST.get("description", "").strip()[:2000],
        "budget": request.POST.get("budget", "").strip(),
        "currency": request.POST.get("currency", "").strip(),
        "city": request.POST.get("city", "").strip()[:60].title(),
        "is_remote": request.POST.get("is_remote") == "on",
    })
    raw_state = request.POST.get("state", "").strip()
    state = normalize_state(raw_state) if raw_state else ""
    if not state and form["city"]:
        state = guess_state(form["city"])
    form["state"] = state

    amount = parse_amount(form["budget"])
    currency = next((c for c in currencies if str(c.pk) == form["currency"]), None)

    if not form["title"]:
        return page("Give the job a title.")
    if amount is None:
        return page("Enter a valid budget.")
    if currency is None:
        return page("Choose a currency.")
    if raw_state and not normalize_state(raw_state):
        return page("Choose a state from the list.")
    if not state and not form["is_remote"]:
        return page("Add where the job is (state and city), or mark it as remote.")

    if HIRE_REQUIRE_FUNDS and currency.my_balance < amount:
        return page(
            f"Your {currency.code} wallet has {currency.symbol}{currency.my_balance:,.2f}. "
            f"Top up at least {currency.symbol}{amount - currency.my_balance:,.2f} more so the worker is guaranteed to be paid."
        )

    with transaction.atomic():
        job = HireJob.objects.create(
            employer=user, title=form["title"], description=form["description"],
            budget=amount, currency=currency,
            loc_state=state, loc_city=form["city"], is_remote=form["is_remote"],
        )
        job = HireJob.objects.select_related("employer", "currency").get(pk=job.pk)
        transaction.on_commit(lambda: broadcast_job_event("gig_new", job))

    # Remember where they are for next time (only fills a blank profile location).
    if state and not getattr(user, "home_state", ""):
        user.home_state = state
        user.home_city = form["city"]
        user.save(update_fields=["home_state", "home_city"])

    messages.success(request, "Your job is live. People nearby can see it right now.")
    return redirect("hire_job_detail", job_id=job.pk)


class _GigRefused(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


_GIG_REFUSALS = {
    "taken": "Someone else just took this job.",
    "closed": "This job is no longer open.",
    "own": "You can't accept your own job.",
    "unfunded": "The poster's wallet can't cover this budget right now, so it can't be accepted.",
}


@login_required
@require_POST
def accept_hire_job(request, job_id):
    """
    Instant accept, first come first served. The job row is locked, so two people
    tapping at once can never both win. On success the worker is taken to a chat
    with the poster, and everyone else's feed drops the card live.
    """
    user = request.user
    ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def refuse(reason):
        message = _GIG_REFUSALS.get(reason, "This job can't be accepted.")
        if ajax:
            return JsonResponse({"ok": False, "reason": reason, "message": message}, status=409)
        messages.error(request, message)
        return redirect("hire")

    try:
        with transaction.atomic():
            job = (
                HireJob.objects.select_for_update(of=("self",))
                .select_related("employer", "currency")
                .get(pk=job_id)
            )

            if job.employer_id == user.pk:
                raise _GigRefused("own")
            if job.status != HireJob.Status.OPEN:
                raise _GigRefused("taken" if job.status == HireJob.Status.IN_PROGRESS else "closed")
            if _wallet_balance(job.employer, job.currency) < job.budget:
                raise _GigRefused("unfunded")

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
                hire_request = HireRequest.objects.create(
                    job=job, requester=user, worker=user, status=HireRequest.Status.ACCEPTED,
                )

            # One hire per job: close out every other pending offer / application.
            for pending in (
                HireRequest.objects.filter(job=job, status=HireRequest.Status.PENDING)
                .exclude(pk=hire_request.pk).select_related("requester", "worker")
            ):
                pending.status = HireRequest.Status.DECLINED
                pending.save(update_fields=["status", "updated_at"])
                other = pending.requester if pending.requester_id != pending.worker_id else pending.worker
                Notification.objects.create(
                    user=other, notification_type=Notification.NotificationType.HIRE,
                    title="Hire request closed", body=f"\"{job.title}\" has been filled.",
                    link=reverse("hire_job_detail", args=[job.pk]),
                )

            conversation = get_or_create_direct_conversation(job.employer, user)
            chat_message = Message.objects.create(
                conversation=conversation, sender=user,
                message_type=Message.MessageType.HIRE, content=f"Accepted: {job.title}",
            )
            conversation.updated_at = timezone.now()
            conversation.save(update_fields=["updated_at"])
            push_message(chat_message)

            Notification.objects.create(
                user=job.employer, notification_type=Notification.NotificationType.HIRE,
                title="Your job was accepted",
                body=f"{_display(user)} accepted \"{job.title}\".",
                link=reverse("chat", args=[conversation.pk]),
            )

            chat_url = reverse("chat", args=[conversation.pk])
            worker_name = _display(user)
            employer_id = job.employer_id
            job_title = job.title
            job_pk = job.pk

            transaction.on_commit(lambda: broadcast_job_event("gig_taken", job))
            transaction.on_commit(lambda: notify_user(
                employer_id, "gig_accepted",
                job_id=job_pk, title=job_title, worker=worker_name, chat_url=chat_url,
            ))

    except HireJob.DoesNotExist:
        if ajax:
            return JsonResponse({"ok": False, "reason": "missing", "message": "That job no longer exists."}, status=404)
        raise Http404
    except _GigRefused as refused:
        return refuse(refused.reason)

    if ajax:
        return JsonResponse({
            "ok": True, "chat_url": chat_url,
            "job_url": reverse("hire_job_detail", args=[job_pk]),
        })

    messages.success(request, "Job accepted. Say hi in the chat.")
    return redirect(chat_url)


@login_required
def hire_job_detail(request, job_id):
    job = get_object_or_404(HireJob.objects.select_related("employer", "currency"), pk=job_id)
    is_employer = request.user == job.employer

    hire_requests = list(
        job.requests.select_related("requester", "worker")
        .annotate(is_paid=Exists(HirePayment.objects.filter(hire_request=OuterRef("pk"))))
        .order_by("-created_at")
    )

    # Per-request, view-only flags so the template never re-derives permissions.
    my_request = None
    for hr in hire_requests:
        hr.responder = _hire_responder(hr)
        hr.can_respond = (request.user == hr.responder and hr.status == HireRequest.Status.PENDING)
        hr.can_cancel = (request.user == hr.requester and hr.status == HireRequest.Status.PENDING)
        hr.can_pay = (is_employer and hr.status == HireRequest.Status.ACCEPTED and not hr.is_paid)
        hr.is_mine = request.user in (hr.requester, hr.worker)
        if not is_employer and hr.requester_id == hr.worker_id and hr.requester == request.user:
            my_request = hr

    can_apply = (
        not is_employer
        and job.status == HireJob.Status.OPEN
        and my_request is None
    )

    return render(request, "hire_job_detail.html", {
        "job": job,
        "hire_requests": hire_requests,
        "is_employer": is_employer,
        "my_request": my_request,
        "can_apply": can_apply,
        "can_close": is_employer and job.status == HireJob.Status.OPEN,
    })


@login_required
@require_POST
def apply_to_hire_job(request, job_id):
    """A worker applies to an open job directly, instead of waiting to be found."""
    job = get_object_or_404(HireJob, pk=job_id)

    if request.user == job.employer:
        messages.error(request, "You can't apply to your own job.")
        return redirect("hire_job_detail", job_id=job.pk)

    if job.status != HireJob.Status.OPEN:
        messages.error(request, "This job is no longer open.")
        return redirect("hire_job_detail", job_id=job.pk)

    already_applied = HireRequest.objects.filter(
        job=job, requester=request.user, worker=request.user,
    ).exclude(status__in=[HireRequest.Status.DECLINED, HireRequest.Status.CANCELLED]).exists()

    if already_applied:
        messages.error(request, "You've already applied to this job.")
        return redirect("hire_job_detail", job_id=job.pk)

    message_text = request.POST.get("message", "").strip()
    proposed_amount = parse_amount(request.POST.get("proposed_amount"))

    with transaction.atomic():
        HireRequest.objects.create(
            job=job, requester=request.user, worker=request.user,
            message=message_text, proposed_amount=proposed_amount,
        )

        Notification.objects.create(
            user=job.employer, notification_type=Notification.NotificationType.HIRE,
            title="New applicant", body=f"@{request.user.username} applied to \"{job.title}\".",
            link=reverse("hire_job_detail", args=[job.pk]),
        )

    messages.success(request, "Application sent.")
    return redirect("hire_job_detail", job_id=job.pk)


@login_required
def send_hire_request(request, job_id, username):
    job = get_object_or_404(HireJob, pk=job_id, status=HireJob.Status.OPEN)
    worker = get_object_or_404(User, username__iexact=username, is_active=True)

    if request.user != job.employer:
        messages.error(request, "Only the job's employer can send a hire request.")
        return redirect("hire_job_detail", job_id=job.pk)

    if worker == request.user:
        messages.error(request, "You cannot hire yourself.")
        return redirect("hire_job_detail", job_id=job.pk)

    already_sent = HireRequest.objects.filter(job=job, worker=worker).exclude(
        status__in=[HireRequest.Status.DECLINED, HireRequest.Status.CANCELLED],
    ).exists()
    if already_sent:
        messages.info(request, f"You already have an open request with @{worker.username} for this job.")
        return redirect("hire_job_detail", job_id=job.pk)

    if request.method != "POST":
        return render(request, "send_hire_request.html", {"job": job, "worker": worker})

    message_text = request.POST.get("message", "").strip()
    proposed_amount = parse_amount(request.POST.get("proposed_amount"))

    with transaction.atomic():
        HireRequest.objects.create(
            job=job, requester=request.user, worker=worker,
            message=message_text, proposed_amount=proposed_amount,
        )

        conversation = get_or_create_direct_conversation(request.user, worker)

        message = Message.objects.create(
            conversation=conversation, sender=request.user,
            message_type=Message.MessageType.HIRE, content=f"Hire request: {job.title}",
        )
        push_message(message)

        Notification.objects.create(
            user=worker, notification_type=Notification.NotificationType.HIRE,
            title="New hire request", body=f"@{request.user.username} wants to hire you.",
            link=reverse("hire_job_detail", args=[job.pk]),
        )

    return redirect("chat", conversation_id=conversation.pk)


@login_required
@require_POST
def respond_hire_request(request, request_id, action):
    """Accept or decline a pending request. Only _hire_responder() may do this."""
    if action not in ("accept", "decline"):
        raise Http404

    hire_request = get_object_or_404(
        HireRequest.objects.select_related("job", "job__employer", "requester", "worker"), pk=request_id,
    )

    if request.user != _hire_responder(hire_request):
        messages.error(request, "You can't respond to this request.")
        return redirect("hire_job_detail", job_id=hire_request.job_id)

    if hire_request.status != HireRequest.Status.PENDING:
        messages.info(request, "This request has already been responded to.")
        return redirect("hire_job_detail", job_id=hire_request.job_id)

    job = hire_request.job
    other_party = hire_request.requester if request.user == hire_request.worker else hire_request.worker

    with transaction.atomic():
        if action == "accept":
            hire_request.status = HireRequest.Status.ACCEPTED
            hire_request.save(update_fields=["status", "updated_at"])

            if job.status == HireJob.Status.OPEN:
                job.status = HireJob.Status.IN_PROGRESS
                job.accepted_by = hire_request.worker
                job.accepted_at = timezone.now()
                job.save(update_fields=["status", "accepted_by", "accepted_at", "updated_at"])
                transaction.on_commit(lambda: broadcast_job_event("gig_taken", job))

            # One hire per job: everything else still waiting on an answer is moot now.
            other_pending = HireRequest.objects.filter(
                job=job, status=HireRequest.Status.PENDING,
            ).exclude(pk=hire_request.pk)
            for pending in other_pending.select_related("requester", "worker"):
                pending.status = HireRequest.Status.DECLINED
                pending.save(update_fields=["status", "updated_at"])
                declined_other = pending.requester if pending.requester != pending.worker else pending.worker
                Notification.objects.create(
                    user=declined_other, notification_type=Notification.NotificationType.HIRE,
                    title="Hire request closed", body=f"\"{job.title}\" has been filled.",
                    link=reverse("hire_job_detail", args=[job.pk]),
                )

            Notification.objects.create(
                user=other_party, notification_type=Notification.NotificationType.HIRE,
                title="Hire request accepted", body=f"@{request.user.username} accepted \"{job.title}\".",
                link=reverse("hire_job_detail", args=[job.pk]),
            )
            messages.success(request, "Accepted. The job is now in progress.")

        else:
            hire_request.status = HireRequest.Status.DECLINED
            hire_request.save(update_fields=["status", "updated_at"])

            Notification.objects.create(
                user=other_party, notification_type=Notification.NotificationType.HIRE,
                title="Hire request declined", body=f"@{request.user.username} declined \"{job.title}\".",
                link=reverse("hire_job_detail", args=[job.pk]),
            )
            messages.success(request, "Declined.")

    return redirect("hire_job_detail", job_id=job.pk)


@login_required
@require_POST
def cancel_hire_request(request, request_id):
    """The side that sent a request can retract it while it's still pending."""
    hire_request = get_object_or_404(HireRequest.objects.select_related("job"), pk=request_id)

    if request.user != hire_request.requester:
        messages.error(request, "You can't cancel this request.")
        return redirect("hire_job_detail", job_id=hire_request.job_id)

    if hire_request.status != HireRequest.Status.PENDING:
        messages.info(request, "This request can no longer be cancelled.")
        return redirect("hire_job_detail", job_id=hire_request.job_id)

    hire_request.status = HireRequest.Status.CANCELLED
    hire_request.save(update_fields=["status", "updated_at"])
    messages.success(request, "Request cancelled.")
    return redirect("hire_job_detail", job_id=hire_request.job_id)


@login_required
@require_POST
def complete_hire_request(request, request_id):
    """
    Employer pays the accepted worker and closes out the job. The only place money
    moves for a hire: uses send_wallet_payment() for the same locking, ledger and
    receipt discipline as every other payment, tagged HIRE_PAYMENT.
    """
    hire_request = get_object_or_404(
        HireRequest.objects.select_related("job", "job__employer", "job__currency", "worker"), pk=request_id,
    )
    job = hire_request.job

    if request.user != job.employer:
        messages.error(request, "Only the job's employer can release payment.")
        return redirect("hire_job_detail", job_id=job.pk)

    if hire_request.status != HireRequest.Status.ACCEPTED:
        messages.error(request, "This request isn't in a payable state.")
        return redirect("hire_job_detail", job_id=job.pk)

    if HirePayment.objects.filter(hire_request=hire_request).exists():
        messages.info(request, "This request has already been paid.")
        return redirect("hire_job_detail", job_id=job.pk)

    amount = hire_request.proposed_amount or job.budget

    try:
        with transaction.atomic():
            txn, _ = send_wallet_payment(
                job.employer, hire_request.worker, job.currency, amount,
                description=f"Hire payment: {job.title}",
                transaction_type=PheralTransaction.TransactionType.HIRE_PAYMENT,
            )
            HirePayment.objects.create(hire_request=hire_request, transaction=txn)

            hire_request.status = HireRequest.Status.COMPLETED
            hire_request.save(update_fields=["status", "updated_at"])

            job.status = HireJob.Status.COMPLETED
            job.save(update_fields=["status", "updated_at"])

            receipt_reference = Receipt.objects.filter(transaction=txn).values_list("reference", flat=True).first()
            Notification.objects.create(
                user=hire_request.worker, notification_type=Notification.NotificationType.PAYMENT,
                title="Hire payment received",
                body=f"@{job.employer.username} paid {job.currency.symbol}{amount:,.2f} for \"{job.title}\".",
                link=reverse("receipt_detail", args=[receipt_reference]) if receipt_reference else "",
            )
    except InsufficientBalance:
        messages.error(request, f"Insufficient {job.currency.code} wallet balance to pay {job.currency.symbol}{amount:,.2f}.")
        return redirect("hire_job_detail", job_id=job.pk)

    messages.success(request, f"Paid {job.currency.symbol}{amount:,.2f} and marked the job complete.")
    return redirect("hire_job_detail", job_id=job.pk)


@login_required
@require_POST
def close_hire_job(request, job_id):
    """Employer withdraws an open listing that hasn't been filled yet."""
    job = get_object_or_404(HireJob, pk=job_id, employer=request.user)

    if job.status != HireJob.Status.OPEN:
        messages.error(request, "Only an open job can be closed this way.")
        return redirect("hire_job_detail", job_id=job.pk)

    with transaction.atomic():
        job.status = HireJob.Status.CANCELLED
        job.save(update_fields=["status", "updated_at"])
        transaction.on_commit(lambda: broadcast_job_event("gig_closed", job))

        pending = HireRequest.objects.filter(job=job, status=HireRequest.Status.PENDING).select_related(
            "requester", "worker",
        )
        for hr in pending:
            hr.status = HireRequest.Status.CANCELLED
            hr.save(update_fields=["status", "updated_at"])
            other = hr.requester if hr.requester != hr.worker else hr.worker
            Notification.objects.create(
                user=other, notification_type=Notification.NotificationType.HIRE,
                title="Job closed", body=f"\"{job.title}\" was closed by the employer.",
            )

    messages.success(request, "Job closed.")
    return redirect("hire_job_detail", job_id=job.pk)


# ============================================================
# NOTIFICATIONS
# ============================================================

@login_required
def notifications(request):
    notification_list = Notification.objects.filter(user=request.user).order_by("-created_at")
    return render(request, "notifications.html", {"notifications": notification_list})


@login_required
def mark_notification_read(request, notification_id):
    notification = get_object_or_404(Notification, pk=notification_id, user=request.user)
    notification.is_read = True
    notification.save(update_fields=["is_read"])
    return redirect(request.META.get("HTTP_REFERER", "/notifications/"))


@login_required
def mark_all_notifications_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return redirect("notifications")


# ============================================================
# AGENT MODE
# ============================================================

def _finish_agent_command(command, status, result):
    command.status = status
    command.result = result
    command.completed_at = timezone.now()
    command.save(update_fields=["status", "result", "completed_at"])


def _run_agent_command(command):
    """Supports:  @agent msg @username text...   and   @agent pay @username amount"""
    user = command.user
    raw = command.command.strip()
    lowered = raw.lower()

    command.status = AgentCommand.Status.PROCESSING
    command.save(update_fields=["status"])

    if lowered.startswith("@agent msg "):
        parts = raw.split(" ", 3)
        if len(parts) >= 4:
            recipient = User.objects.filter(username__iexact=parts[2].lstrip("@"), is_active=True).first()
            text = parts[3].strip()

            if recipient and recipient != user and text:
                conversation = get_or_create_direct_conversation(user, recipient)
                message = Message.objects.create(
                    conversation=conversation, sender=user,
                    message_type=Message.MessageType.AGENT, content=text,
                )
                conversation.updated_at = timezone.now()
                conversation.save(update_fields=["updated_at"])
                push_message(message)

                AgentActivity.objects.create(
                    user=user, command=command, conversation=conversation, action="send_message",
                    details={"recipient": recipient.username, "message": text},
                )
                _finish_agent_command(command, AgentCommand.Status.COMPLETED, {
                    "action": "send_message", "recipient": recipient.username, "message": text,
                })
                return

    elif lowered.startswith("@agent pay "):
        parts = raw.split()
        if len(parts) >= 4:
            recipient = User.objects.filter(username__iexact=parts[2].lstrip("@"), is_active=True).first()
            amount = parse_amount(parts[3])
            currency = get_default_currency(user)

            if recipient and recipient != user and amount and currency:
                try:
                    txn, conversation = send_wallet_payment(user, recipient, currency, amount, "Agent payment")
                except InsufficientBalance:
                    _finish_agent_command(command, AgentCommand.Status.FAILED, {"error": "Insufficient Pocket balance."})
                    return

                AgentActivity.objects.create(
                    user=user, command=command, conversation=conversation, transaction=txn, action="payment",
                    details={"recipient": recipient.username, "amount": str(amount), "currency": currency.code},
                )
                _finish_agent_command(command, AgentCommand.Status.COMPLETED, {
                    "action": "payment", "recipient": recipient.username,
                    "amount": str(amount), "currency": currency.code, "reference": txn.reference,
                })
                return

    _finish_agent_command(command, AgentCommand.Status.FAILED, {"error": "Command could not be understood or completed."})


@login_required
def agent(request):
    if request.method == "POST":
        command_text = request.POST.get("command", "").strip()

        if not command_text:
            messages.error(request, "Enter an agent command.")
            return redirect("agent")

        command = AgentCommand.objects.create(
            user=request.user, command=command_text, status=AgentCommand.Status.PENDING,
        )
        _run_agent_command(command)
        return redirect("agent")

    commands = AgentCommand.objects.filter(user=request.user).order_by("-created_at")[:50]
    return render(request, "agent.html", {"commands": commands})


@login_required
def agent_command(request, command_id):
    """Kept for the existing URL. Only a POST runs a pending command (a GET must never move money)."""
    command = get_object_or_404(AgentCommand, pk=command_id, user=request.user)

    if request.method == "POST" and command.status == AgentCommand.Status.PENDING:
        _run_agent_command(command)

    return redirect("agent")


# ============================================================
# PUSH DEVICES / PWA
# ============================================================

@login_required
def register_push_device(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required."}, status=405)

    token = request.POST.get("token", "").strip()
    platform = request.POST.get("platform", PushDevice.Platform.WEB)

    if platform not in PushDevice.Platform.values:
        platform = PushDevice.Platform.WEB

    if not token:
        return JsonResponse({"error": "Push token is required."}, status=400)

    _, created = PushDevice.objects.update_or_create(
        token=token, defaults={"user": request.user, "platform": platform, "is_active": True},
    )
    return JsonResponse({"success": True, "created": created})


def pwa_manifest(request):
    manifest = {
        "name": "Pheral",
        "short_name": "Pheral",
        "description": "Chat. Pay. Hire.",
        "start_url": "/chat_list",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        # Android builds its launch screen from these: a flat colour with the icon
        # centred. background_color matches the icon tile exactly so the tile
        # disappears into it, then the in-app overlay (partials/pwa_splash.html)
        # takes over with the full lockup.
        "background_color": "#080716",
        "theme_color": "#080716",
        "icons": [
            {"src": "/static/images/favicon-48.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/images/favicon-48.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/images/favicon-48.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    response = JsonResponse(manifest)
    response["Cache-Control"] = "no-cache"
    return response


def service_worker(request):
    """
    Offline support that is safe on a shared phone:
      * Pages (wallet, chats, receipts) always come from the network and are never
        stored, so the next person to use the device can't see someone else's data.
      * Only /static/ files are cached, so the app loads fast.
      * If the network is down, a plain "You're offline" page is shown.
    WebSocket traffic is not a fetch event, so the worker never touches it.
    The cache name is v2, so installing this deletes the old v1 cache of pages.
    """
    javascript = """
const STATIC_CACHE = "pheral-static-v2";

const OFFLINE_HTML = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Offline · Pheral</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;font-family:system-ui,sans-serif;background:#fff;color:#1C1730;text-align:center;padding:24px}h1{font-size:20px;margin:0 0 8px}p{margin:0 0 20px;color:#6B6485}button{background:#7C3AED;color:#fff;border:0;border-radius:999px;padding:12px 24px;font-size:14px;font-weight:600}</style></head><body><div><h1>You're offline</h1><p>Check your connection and try again.</p><button onclick="location.reload()">Try again</button></div></body></html>`;

self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", event => {
    event.waitUntil(
        caches.keys()
            .then(keys => Promise.all(keys.filter(key => key !== STATIC_CACHE).map(key => caches.delete(key))))
            .then(() => self.clients.claim())
    );
});

self.addEventListener("fetch", event => {
    const request = event.request;
    if (request.method !== "GET") return;

    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;

    // Pages: network only, never stored.
    if (request.mode === "navigate") {
        event.respondWith(
            fetch(request).catch(() => new Response(OFFLINE_HTML, {
                status: 503,
                headers: { "Content-Type": "text/html; charset=utf-8" },
            }))
        );
        return;
    }

    // Static files: serve the stored copy at once, refresh it in the background.
    if (url.pathname.startsWith("/static/")) {
        event.respondWith(
            caches.open(STATIC_CACHE).then(cache =>
                cache.match(request).then(cached => {
                    const network = fetch(request)
                        .then(response => {
                            if (response.ok) cache.put(request, response.clone());
                            return response;
                        })
                        .catch(() => cached || Response.error());
                    return cached || network;
                })
            )
        );
    }
});
"""
    response = HttpResponse(javascript, content_type="application/javascript")
    response["Cache-Control"] = "no-cache"
    return response