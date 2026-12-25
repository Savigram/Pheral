"""Message reactions and the Pheral Star badge (mobile API).

Mounted in config/urls.py next to the other API modules:  path("api/v1/", include("pheral.features"))
"""
import hashlib
import ipaddress
import logging
import socket
from datetime import timedelta
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests
from django.core.cache import cache

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from rest_framework.response import Response

from . import views as core
from .api import Base, MoneyThrottle, avatar_of, direct_peer, err, idempotent
from .consumers import broadcast_reaction
from .guards import blocked_between, blocked_response
from .models import (Contact, Conversation, ConversationParticipant, Currency, Message, MessageReaction, Notification, PheralStar, PheralTransaction,
                     RevenueRecord, PushDevice, Status, User, VirtualAccount, Wallet, send_mobile_push)
from . import presence_core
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


# ============================================================
# DELETE ACCOUNT
# ============================================================

class DeleteAccountView(Base):
    """POST {"pin": "..."}: close the account for good. Required by Google Play.

    Money safety first: nothing is deleted while there is balance or an unfinished payment.
    Payment records are kept (we must keep them by law) but stripped of the person's identity;
    everything else personal is removed or blanked.
    """
    throttle_classes = [MoneyThrottle]

    @requires_pin
    def post(self, request):
        user = request.user
        balance = [w for w in Wallet.objects.filter(user=user).select_related("currency") if w.balance > 0]
        if balance:
            w = balance[0]
            return err("balance_left", f"Move your {w.currency.symbol}{w.balance:,.2f} out of Pocket first, "
                                       "then you can delete your account.", 409)
        if PheralTransaction.objects.filter(Q(sender=user) | Q(recipient=user),
                                            status=PheralTransaction.Status.PENDING).exists():
            return err("pending_payment", "You have a payment still in progress. Try again once it finishes.", 409)

        with transaction.atomic():
            # 1. Sign every device out for good.
            try:
                from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
                for t in OutstandingToken.objects.filter(user=user):
                    BlacklistedToken.objects.get_or_create(token=t)
            except Exception:
                logger.exception("Could not blacklist tokens for user %s", user.pk)
            PushDevice.objects.filter(user=user).update(is_active=False)

            # 2. Groups: hand over admin if this person was the only one, then leave.
            for part in ConversationParticipant.objects.filter(
                    user=user, conversation__conversation_type=Conversation.ConversationType.GROUP):
                if part.is_admin and not ConversationParticipant.objects.filter(
                        conversation=part.conversation, is_admin=True).exclude(user=user).exists():
                    heir = (ConversationParticipant.objects.filter(conversation=part.conversation)
                            .exclude(user=user).order_by("joined_at").first())
                    if heir:
                        heir.is_admin = True
                        heir.save(update_fields=["is_admin"])
                part.delete()

            # 3. Personal content: contacts, statuses, reactions, Star, and the words of their messages
            #    (payment cards stay, they are financial records).
            Contact.objects.filter(Q(owner=user) | Q(contact_user=user)).delete()
            Status.objects.filter(user=user).delete()
            MessageReaction.objects.filter(user=user).delete()
            PheralStar.objects.filter(user=user).delete()
            Message.objects.filter(sender=user, is_deleted=False).exclude(
                message_type__in=("payment", "money", "request", "collection", "system")).update(is_deleted=True, content="")
            VirtualAccount.objects.filter(user=user).update(is_active=False)

            # 4. The account itself: blanked, locked, and the phone number freed for anyone to sign up with.
            user.is_active = False
            user.is_active_user = False
            user.username = f"deleted{user.pk}"
            user.phone_number = f"deleted:{user.pk}"
            user.first_name = "Deleted"
            user.last_name = "account"
            user.email = None
            user.bio = ""
            user.avatar = None
            user.pin_hash = ""
            user.referral_code = None
            user.set_unusable_password()
            user.save()
        forget_star_cache()
        return Response({"deleted": True})

# ============================================================
# ONLINE / LAST SEEN
# ============================================================

class PresenceView(Base):
    """GET /users/<username>/presence/ -> {"hidden", "online", "last_seen"}.

    Like WhatsApp: if either of you hides it, neither sees the other's. Blocked people see nothing.
    """

    def get(self, request, username):
        other = get_object_or_404(User, username__iexact=username.lstrip("@"), is_active=True)
        me = request.user
        if other.pk == me.pk:
            return Response({"hidden": False, "online": True, "last_seen": None})
        if blocked_between(me, other) or me.hide_presence or other.hide_presence:
            return Response({"hidden": True, "online": False, "last_seen": None})
        seen = other.last_seen
        return Response({"hidden": False, "online": presence_core.is_online(other.pk),
                         "last_seen": seen.isoformat() if seen else None})


class PrivacyView(Base):
    """GET/PATCH /privacy/ -> {"hide_presence": bool}."""

    def get(self, request):
        return Response({"hide_presence": bool(request.user.hide_presence)})

    def patch(self, request):
        value = request.data.get("hide_presence")
        if isinstance(value, str):
            value = value.strip().lower() in ("1", "true", "yes", "on")
        if value is None:
            return err("invalid", "hide_presence is required.")
        request.user.hide_presence = bool(value)
        request.user.save(update_fields=["hide_presence"])
        return Response({"hide_presence": bool(request.user.hide_presence)})


# ============================================================
# LINK PREVIEWS
# ============================================================

PREVIEW_MAX_BYTES = 400 * 1024
PREVIEW_UA = "Mozilla/5.0 (compatible; PheralLinkPreview/1.0; +https://pheral-ydzk.onrender.com)"


def _host_is_public(host):
    """False for anything that points inside our own network (stops people using us to probe it)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        except ValueError:
            return False
    return True


class _HeadParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = ""
        self._in_title = False
        self.done = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"].strip()
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "head":
            self.done = True

    def handle_data(self, data):
        if self._in_title and len(self.title) < 300:
            self.title += data


def fetch_link_preview(url):
    """Returns {"url","title","description","image","site"} or None. Never raises."""
    current = url
    try:
        for _ in range(4):                                   # follow a few redirects, checking each hop
            parts = urlparse(current)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
                return None
            if parts.port not in (None, 80, 443) or not _host_is_public(parts.hostname):
                return None
            r = requests.get(current, headers={"User-Agent": PREVIEW_UA, "Accept": "text/html,*/*;q=0.5"},
                             timeout=(3, 4), stream=True, allow_redirects=False)
            if r.is_redirect or r.is_permanent_redirect:
                nxt = r.headers.get("Location")
                r.close()
                if not nxt:
                    return None
                current = urljoin(current, nxt)
                continue
            break
        else:
            return None
        if r.status_code >= 400 or "html" not in (r.headers.get("Content-Type") or "").lower():
            r.close()
            return None
        body = b""
        for chunk in r.iter_content(16384):
            body += chunk
            if len(body) >= PREVIEW_MAX_BYTES or b"</head>" in body.lower():
                break
        r.close()
        enc = r.encoding or "utf-8"
        parser = _HeadParser()
        parser.feed(body.decode(enc, errors="replace"))
        m = parser.meta
        title = m.get("og:title") or m.get("twitter:title") or parser.title.strip()
        if not title:
            return None
        image = m.get("og:image") or m.get("twitter:image") or ""
        if image:
            image = urljoin(current, image)
            if urlparse(image).scheme not in ("http", "https"):
                image = ""
        return {
            "url": url,
            "title": title[:160],
            "description": (m.get("og:description") or m.get("twitter:description") or m.get("description") or "")[:240],
            "image": image[:500],
            "site": (m.get("og:site_name") or urlparse(current).hostname or "")[:80],
        }
    except Exception:
        logger.info("link preview failed for %s", url, exc_info=True)
        return None


class LinkPreviewView(Base):
    """GET /link-preview/?url=...  Cached for a day. Returns {"preview": null} when there is nothing to show."""

    def get(self, request):
        url = (request.query_params.get("url") or "").strip()
        if not url or len(url) > 800 or not url.lower().startswith(("http://", "https://")):
            return err("invalid", "Send a web address.")
        rate_key = f"lp_rate:{request.user.pk}"
        n = cache.get(rate_key, 0)
        if n >= 30:
            return err("throttled", "Too many previews, try again in a minute.", 429)
        cache.set(rate_key, n + 1, 60)
        key = "lp:" + hashlib.sha1(url.encode()).hexdigest()
        hit = cache.get(key)
        if hit is None:
            data = fetch_link_preview(url)
            hit = data or {}
            cache.set(key, hit, 86400 if data else 3600)
        return Response({"preview": hit or None})


class ReportUserView(Base):
    """Report a person. Goes to staff in Django admin."""
    def post(self, request, username):
        from .models import UserReport
        target = User.objects.filter(username__iexact=username.lstrip("@"), is_active=True).first()
        if not target or target.pk == request.user.pk:
            return err("invalid", "That person can't be reported.")
        reason = str(request.data.get("reason", "")).strip()[:40] or "other"
        details = str(request.data.get("details", "")).strip()[:1000]
        recent = UserReport.objects.filter(reporter=request.user, reported=target,
                                           created_at__gte=timezone.now() - timedelta(hours=24)).exists()
        if not recent:
            UserReport.objects.create(reporter=request.user, reported=target, reason=reason, details=details)
        return Response({"ok": True})


class CommonGroupsView(Base):
    """Groups you and this person are both in."""
    def get(self, request, username):
        target = User.objects.filter(username__iexact=username.lstrip("@"), is_active=True).first()
        if not target:
            return err("not_found", "We couldn't find that person.", 404)
        mine = ConversationParticipant.objects.filter(user=request.user, conversation__conversation_type="group").values_list("conversation_id", flat=True)
        convs = Conversation.objects.filter(pk__in=mine, participants__user=target).distinct()[:50]
        out = []
        for c in convs:
            try:
                av = c.avatar.url if c.avatar else None
            except Exception:
                av = None
            out.append({"id": c.pk, "name": c.name, "avatar": av,
                        "members": c.participants.count()})
        return Response({"results": out})


urlpatterns = [
    path("users/<str:username>/report/", ReportUserView.as_view()),
    path("users/<str:username>/common-groups/", CommonGroupsView.as_view()),
    path("messages/<int:pk>/react/", ReactView.as_view()),
    path("messages/<int:pk>/reactions/", ReactionListView.as_view()),
    path("star/", StarView.as_view()),
    path("account/delete/", DeleteAccountView.as_view()),
    path("users/<str:username>/presence/", PresenceView.as_view()),
    path("privacy/", PrivacyView.as_view()),
    path("link-preview/", LinkPreviewView.as_view()),
]
