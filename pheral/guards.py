"""
Small safety checks shared by api.py and api_more.py: blocking and the daily money limit.
Imports only models and Django, so both API files can use it without importing each other.
"""
from decimal import Decimal

from django.conf import settings
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.response import Response

from .models import Block, PheralTransaction

# Money leaving the user's wallet counts toward the daily limit.
_OUT = [
    PheralTransaction.TransactionType.TRANSFER, PheralTransaction.TransactionType.WITHDRAWAL,
    PheralTransaction.TransactionType.AIRTIME, PheralTransaction.TransactionType.DATA,
    PheralTransaction.TransactionType.GROUP_TRANSFER, PheralTransaction.TransactionType.CARD_FUNDING,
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
    return Decimal(str(getattr(settings, "DAILY_SEND_LIMIT", "0") or "0"))


def check_daily_limit(user, amount, currency):
    """None if allowed, else an error Response. Applies to the default currency only; 0 turns it off."""
    limit = daily_limit()
    if limit <= 0 or currency.code.upper() != "NGN":
        return None
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    used = (PheralTransaction.objects
            .filter(sender=user, currency=currency, transaction_type__in=_OUT, created_at__gte=start)
            .exclude(status__in=[PheralTransaction.Status.FAILED, PheralTransaction.Status.CANCELLED,
                                 PheralTransaction.Status.REVERSED])
            .aggregate(t=Sum("amount"))["t"] or Decimal("0"))
    if used + Decimal(str(amount)) > limit:
        left = max(limit - used, Decimal("0"))
        return _err("daily_limit", f"Daily limit reached. You can still send {currency.symbol}{left:,.0f} today "
                                   f"(limit {currency.symbol}{limit:,.0f}).", 403)
    return None