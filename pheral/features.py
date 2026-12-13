"""Message reactions and the Pheral Star badge (mobile API).

Mounted in config/urls.py next to the other API modules:  path("api/v1/", include("pheral.features"))
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.response import Response

from . import views as core
from .api import Base, MoneyThrottle, avatar_of, direct_peer, err, idempotent
from .consumers import broadcast_reaction
from .guards import blocked_between, blocked_response
from .models import (Currency, Message, MessageReaction, Notification, PheralStar, PheralTransaction,
                     RevenueRecord, send_mobile_push)
from .pin_core import requires_pin
from .star_core import forget_star_cache, star_price_ngn

logger = logging.getLogger("pheral")

STAR_DAYS = 30
STAR_PERKS = [
    {"title": "Star badge", "body": "Shown beside your name in chats, groups and your profile."},
    {"title": "Early access", "body": "Try new features before everyone else."},
]


# ============================================================
# REACTIONS
# ============================================================

def _valid_emoji(value):
    value = (value or "").strip()
    return value if 0 < len(value) <= 16 and not any(ch.isalnum() for ch in value) else None


def _message_for(user, pk):
    m = get_object_or_404(Message.objects.select_related("conversation", "sender"), pk=pk, is_deleted=False,
                          conversation__participants__user=user, conversation__is_active=True)
    return m


class ReactView(Base):
    """PUT {"emoji": "❤️"}: react. The same emoji again removes it; a different one replaces it. DELETE removes."""

    def put(self, request, pk):
        m = _message_for(request.user, pk)
        if m.message_type == "system":
            return err("invalid", "You can't react to this.")
        peer = direct_peer(m.conversation, request.user)
        if peer is not None and blocked_between(request.user, peer):
            return blocked_response()
        emoji = _valid_emoji(request.data.get("emoji"))
        if not emoji:
            return err("invalid", "Choose an emoji.")
        mine = MessageReaction.objects.filter(message=m, user=request.user).first()
        added = False
        if mine and mine.emoji == emoji:
            mine.delete()
        elif mine:
            mine.emoji = emoji
            mine.save(update_fields=["emoji"])
            added = True
        else:
            MessageReaction.objects.create(message=m, user=request.user, emoji=emoji)
            added = True
        m = Message.objects.prefetch_related("reactions").get(pk=m.pk)
        transaction.on_commit(lambda: broadcast_reaction(m))
        if added and m.sender_id and m.sender_id != request.user.pk:
            who = request.user.first_name or request.user.username
            preview = (m.content or "your message")[:60]
            transaction.on_commit(lambda: send_mobile_push(
                m.sender_id, who, f"reacted {emoji} to: {preview}", f"chat:{m.conversation_id}",
                {"kind": "chat", "conv": m.conversation_id, "group": "0", "who": who,
                 "text": f"reacted {emoji} to: {preview}"}))
        from .consumers import reaction_summary
        return Response({"message_id": m.pk, "reactions": reaction_summary(m)})

    def delete(self, request, pk):
        m = _message_for(request.user, pk)
        MessageReaction.objects.filter(message=m, user=request.user).delete()
        m = Message.objects.prefetch_related("reactions").get(pk=m.pk)
        transaction.on_commit(lambda: broadcast_reaction(m))
        from .consumers import reaction_summary
        return Response({"message_id": m.pk, "reactions": reaction_summary(m)})


class ReactionListView(Base):
    """Who reacted with what (the sheet you open by tapping a reaction)."""

    def get(self, request, pk):
        m = _message_for(request.user, pk)
        rows = MessageReaction.objects.filter(message=m).select_related("user").order_by("-created_at")
        return Response({"results": [
            {"user_id": r.user_id, "name": "You" if r.user_id == request.user.pk else r.user.display_name,
             "username": r.user.username, "avatar": avatar_of(r.user), "emoji": r.emoji, "mine": r.user_id == request.user.pk}
            for r in rows]})


# ============================================================
# PHERAL STAR
# ============================================================

def _star_for(user):
    star = PheralStar.objects.filter(user=user).first()
    return star if star and star.is_active else None


def _price_for(user):
    """(amount, currency) in the person's own Pocket currency, or (None, None) when it can't be priced."""
    currency = core.get_default_currency(user)
    if currency is None:
        return None, None
    ngn = Currency.objects.filter(code="NGN").first()
    if ngn is None:
        return None, None
    base = Decimal(str(star_price_ngn()))
    if currency.pk == ngn.pk:
        return base, currency
    converted = core.convert_amount(base, ngn, currency)
    return (converted, currency) if converted else (None, None)


class StarView(Base):
    throttle_classes = [MoneyThrottle]

    def get(self, request):
        star = _star_for(request.user)
        amount, currency = _price_for(request.user)
        return Response({
            "active": star is not None,
            "expires_at": star.expires_at.isoformat() if star else None,
            "free": bool(star and star.granted_free),
            "price": ({"amount": str(amount), "currency": currency.code, "symbol": currency.symbol,
                       "days": STAR_DAYS} if amount else None),
            "perks": STAR_PERKS,
        })

    @requires_pin
    @idempotent
    def post(self, request):
        amount, currency = _price_for(request.user)
        if not amount:
            return err("unavailable", "Star isn't available for your Pocket yet.")
        txn, error = core._debit_wallet_for_bill(
            request.user, amount, currency, PheralTransaction.TransactionType.STAR,
            description="Pheral Star, 1 month", metadata={"product": "star", "days": STAR_DAYS})
        if error:
            return err("insufficient_balance", error, 402)
        try:
            now = timezone.now()
            with transaction.atomic():
                star = PheralStar.objects.select_for_update().filter(user=request.user).first()
                base = star.expires_at if (star and star.expires_at > now) else now
                expires = base + timedelta(days=STAR_DAYS)
                if star:
                    star.expires_at, star.last_transaction, star.granted_free = expires, txn, False
                    star.save(update_fields=["expires_at", "last_transaction", "granted_free", "updated_at"])
                else:
                    star = PheralStar.objects.create(user=request.user, expires_at=expires, last_transaction=txn)
                txn.status = PheralTransaction.Status.COMPLETED
                txn.completed_at = now
                txn.save(update_fields=["status", "completed_at"])
                RevenueRecord.objects.create(
                    user=request.user, revenue_type=RevenueRecord.RevenueType.STAR, amount=amount, currency=currency,
                    transaction=txn, description="Pheral Star, 1 month")
                Notification.objects.create(
                    user=request.user, notification_type="system", title="You're a Pheral Star",
                    body=f"Your Star badge is active until {expires:%d %b %Y}.", link="star")
        except Exception:
            logger.exception("Star activation failed after payment %s; refunding", txn.reference)
            core._refund_failed_bill(txn)
            return err("failed", "We couldn't activate Star. You were not charged.", 500)
        forget_star_cache()
        return Response({"active": True, "expires_at": star.expires_at.isoformat(), "reference": txn.reference,
                         "paid": str(amount), "symbol": currency.symbol}, status=201)


urlpatterns = [
    path("messages/<int:pk>/react/", ReactView.as_view()),
    path("messages/<int:pk>/reactions/", ReactionListView.as_view()),
    path("star/", StarView.as_view()),
]