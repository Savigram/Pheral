"""
Small safety checks shared by api.py and api_more.py: blocking and the daily money limit.
Imports only models and Django, so both API files can use it without importing each other.
"""
from decimal import Decimal

from django.conf import settings
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.response import Response

from .models import Block, Currency, PheralTransaction, VirtualAccount, Wallet

# Money leaving the user's wallet counts toward the daily limit.
_OUT = [
    PheralTransaction.TransactionType.TRANSFER, PheralTransaction.TransactionType.WITHDRAWAL,
    PheralTransaction.TransactionType.AIRTIME, PheralTransaction.TransactionType.DATA,
    PheralTransaction.TransactionType.GROUP_TRANSFER, PheralTransaction.TransactionType.CARD_FUNDING,
    PheralTransaction.TransactionType.FX,
]


def _err(code, message, http=400):
    return Response({"error": {"code": code, "message": message}}, status=http)


def blocked_between(a, b):
    """True when either user has blocked the other."""
    return Block.objects.filter(Q(blocker=a, blocked=b) | Q(blocker=b, blocked=a)).exists()


def blocked_ids(user):
    """Ids of everyone who has a block with `user` in either direction."""
    rows = Block.objects.filter(Q(blocker=user) | Q(blocked=user)).values_list("blocker_id", "blocked_id")
    ids = {x for pair in rows for x in pair}
    ids.discard(user.pk)
    return ids


def blocked_response():
    # Same words whoever blocked whom, so nobody learns they were blocked.
    return _err("blocked", "You can't do that with this person.", 403)


def daily_limit():
    """Optional flat override (settings.DAILY_SEND_LIMIT > 0 applies to everyone, whatever their level)."""
    return Decimal(str(getattr(settings, "DAILY_SEND_LIMIT", "0") or "0"))


# ----------------------------------------------------------------------------------------------
# Pocket levels. Naira only. Level 1 = phone number, Level 2 = BVN given (the user has a bank
# account number from us), Level 3 = ID + address (not live yet; shown as "soon").
# settings.POCKET_LEVELS = "cap:daily:monthly_to_bank,cap:daily:monthly_to_bank" for levels 1 and 2.
# ----------------------------------------------------------------------------------------------

LEVEL_NAMES = {1: "Phone number", 2: "BVN verified", 3: "ID and address"}
_DEFAULT_LEVELS = "50000:20000:20000,200000:50000:100000"


def pocket_levels():
    """{1: {cap, daily, monthly}, 2: {...}} as Decimals; 0 means no limit for that number."""
    raw = str(getattr(settings, "POCKET_LEVELS", "") or _DEFAULT_LEVELS)
    out = {}
    for i, part in enumerate(raw.split(","), start=1):
        try:
            cap, daily, monthly = (Decimal(x.strip()) for x in part.split(":"))
        except (ValueError, ArithmeticError):
            continue
        out[i] = {"cap": cap, "daily": daily, "monthly": monthly}
    for i, part in enumerate(_DEFAULT_LEVELS.split(","), start=1):
        if i not in out:
            cap, daily, monthly = (Decimal(x) for x in part.split(":"))
            out[i] = {"cap": cap, "daily": daily, "monthly": monthly}
    return out


def pocket_level(user):
    """2 once the user has a bank account number from us (that needs a BVN), otherwise 1."""
    return 2 if VirtualAccount.objects.filter(user=user, is_active=True).exists() else 1


def _naira(user):
    cur = Currency.objects.filter(code="NGN").first()
    return cur


def _start_of_day():
    return timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)


def _start_of_month():
    return timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


_NOT_COUNTED = [PheralTransaction.Status.FAILED, PheralTransaction.Status.CANCELLED, PheralTransaction.Status.REVERSED]


def _sent_since(user, currency, since, types=None):
    qs = (PheralTransaction.objects
          .filter(sender=user, currency=currency, transaction_type__in=types or _OUT, created_at__gte=since)
          .exclude(status__in=_NOT_COUNTED))
    return qs.aggregate(t=Sum("amount"))["t"] or Decimal("0")


def pocket_balance(user, currency):
    w = Wallet.objects.filter(user=user, currency=currency).first()
    return w.balance if w else Decimal("0")


def pocket_summary(user):
    """Everything the Pocket screens need to draw the limits. None for non-naira users (no limits yet)."""
    naira = _naira(user)
    if not naira:
        return None
    lv = pocket_level(user)
    cfg = pocket_levels()
    mine = cfg[lv]
    flat = daily_limit()
    daily = flat if flat > 0 else mine["daily"]
    balance = pocket_balance(user, naira)
    sent = _sent_since(user, naira, _start_of_day())
    moved = _sent_since(user, naira, _start_of_month(), [PheralTransaction.TransactionType.WITHDRAWAL])
    levels = []
    for n in (1, 2):
        levels.append({"level": n, "name": LEVEL_NAMES[n], "cap": str(cfg[n]["cap"]), "daily": str(cfg[n]["daily"]),
                       "monthly": str(cfg[n]["monthly"]), "done": n < lv, "current": n == lv})
    levels.append({"level": 3, "name": LEVEL_NAMES[3], "soon": True, "done": False, "current": False})
    return {
        "currency": naira.code, "symbol": naira.symbol, "level": lv, "level_name": LEVEL_NAMES[lv],
        "cap": str(mine["cap"]), "daily": str(daily), "monthly": str(mine["monthly"]),
        "balance": str(balance), "sent_today": str(sent), "moved_month": str(moved),
        "room": str(max(mine["cap"] - balance, Decimal("0"))) if mine["cap"] > 0 else None,
        "levels": levels,
    }


def room_in_pocket(user, currency):
    """How much more naira this user's Pocket can take; None means no limit applies."""
    if currency.code.upper() != "NGN":
        return None
    cap = pocket_levels()[pocket_level(user)]["cap"]
    if cap <= 0:
        return None
    return max(cap - pocket_balance(user, currency), Decimal("0"))


def check_pocket_room(user, amount, currency, who="Your"):
    """None if `user`'s Pocket can take `amount` more, else an error Response."""
    room = room_in_pocket(user, currency)
    if room is None or Decimal(str(amount)) <= room:
        return None
    if who == "Your":
        return _err("pocket_full", f"That would take your Pocket over its limit. You can add up to "
                                   f"{currency.symbol}{room:,.0f} more right now.", 403)
    return _err("pocket_full", f"{who}'s Pocket can't take that much right now.", 403)


def check_daily_limit(user, amount, currency):
    """None if allowed, else an error Response. Naira only; the level sets the limit (0 turns it off)."""
    if currency.code.upper() != "NGN":
        return None
    limit = daily_limit()
    if limit <= 0:
        limit = pocket_levels()[pocket_level(user)]["daily"]
    if limit <= 0:
        return None
    used = _sent_since(user, currency, _start_of_day())
    if used + Decimal(str(amount)) > limit:
        left = max(limit - used, Decimal("0"))
        return _err("daily_limit", f"Daily limit reached. You can still send {currency.symbol}{left:,.0f} today "
                                   f"(limit {currency.symbol}{limit:,.0f}).", 403)
    return None


def check_monthly_bank_limit(user, amount, currency):
    """Moving money out to a bank has its own monthly limit. None if allowed."""
    if currency.code.upper() != "NGN":
        return None
    limit = pocket_levels()[pocket_level(user)]["monthly"]
    if limit <= 0:
        return None
    used = _sent_since(user, currency, _start_of_month(), [PheralTransaction.TransactionType.WITHDRAWAL])
    if used + Decimal(str(amount)) > limit:
        left = max(limit - used, Decimal("0"))
        return _err("monthly_limit", f"You can move {currency.symbol}{left:,.0f} more to a bank this month "
                                     f"(limit {currency.symbol}{limit:,.0f}).", 403)
    return None