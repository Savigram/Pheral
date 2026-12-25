"""
Ads: creators, brands and small businesses post an ad, we review it, they pay through Flutterwave
(hosted payment link), and the ad is shown as a "Sponsored" card in the Updates tab until it has had
the views they paid for. Pheral is a messaging app: ads never appear inside chats.

Flow: unpaid -> (payment confirmed) review -> (staff approve) live -> finished.
A rejected ad is refunded through Flutterwave (see refund_ad).
"""
import logging
import re
import random
import uuid
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.urls import path
from django.utils import timezone
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from . import views as core
from .api import Base, MoneyThrottle, err, idempotent, invalid
from .models import Ad, Currency, LedgerEntry, Notification, PheralTransaction, RevenueRecord, Wallet
from .pin_core import requires_pin

logger = logging.getLogger("pheral")

# Views bought -> price in naira. The price is always taken from here, never from the app.
AD_PLANS = [(5000, Decimal("1000")), (12500, Decimal("2500")), (25000, Decimal("5000")), (50000, Decimal("10000"))]
AD_MAX_IMAGE_MB = 8
AD_MAX_OPEN = 5          # ads in review or waiting for payment per person
VIEW_DEDUPE_SECONDS = 6 * 3600


def _plan_price(views):
    for v, p in AD_PLANS:
        if v == views:
            return p
    return None


def _media_url(ad):
    try:
        return ad.media.url if ad.media else None
    except Exception:
        return None


def ad_json(ad, owner=False):
    data = {
        "id": ad.pk, "business": ad.business_name, "text": ad.text, "media": _media_url(ad),
        "cta_kind": ad.cta_kind, "cta_value": ad.cta_value, "owner": ad.user.username,
    }
    if owner:
        data.update({
            "status": ad.status, "reject_reason": ad.reject_reason, "plan_views": ad.plan_views,
            "amount": str(ad.amount), "views": ad.views_served, "clicks": ad.clicks, "paid_with": ad.pay_method,
            "created_at": ad.created_at.isoformat(), "refunded": bool(ad.refunded_at),
        })
    return data


def _clean_cta(kind, value):
    """Returns (value, problem). The button must lead somewhere safe."""
    value = (value or "").strip()
    if kind == "none":
        return "", None
    if kind == "pheral":
        return "", None          # opens a chat with the advertiser on Pheral, no number needed
    if kind == "call":
        digits = re.sub(r"\D", "", value)
        if digits.startswith("0") and len(digits) == 11:
            digits = "234" + digits[1:]
        if not (10 <= len(digits) <= 15):
            return "", "Enter a valid phone number."
        return digits, None
    if kind == "link":
        if not re.match(r"^https?://[^\s]+\.[^\s]+$", value, re.I) or len(value) > 300:
            return "", "Enter a full link that starts with https://"
        return value, None
    return "", "Pick a button."


class AdPlansView(Base):
    def get(self, request):
        from rest_framework.response import Response
        return Response({"currency": "NGN", "plans": [{"views": v, "amount": str(p)} for v, p in AD_PLANS]})


class AdsView(Base):
    """GET: my ads. POST: create an ad (unpaid until the Flutterwave payment is confirmed, then it goes to review)."""
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        from rest_framework.response import Response
        ads = Ad.objects.filter(user=request.user).select_related("user")[:60]
        return Response({"results": [ad_json(a, owner=True) for a in ads]})

    def post(self, request):
        from rest_framework.response import Response
        d = request.data
        business = str(d.get("business", "")).strip()[:80]
        text = str(d.get("text", "")).strip()[:300]
        kind = str(d.get("cta_kind", "none")).strip()
        problems = {}
        if not business:
            problems["business"] = "Add your business or creator name."
        if not text:
            problems["text"] = "Write your post."
        if kind not in ("none", "pheral", "call", "link"):
            problems["cta_kind"] = "Pick a button."
        value, bad = _clean_cta(kind, d.get("cta_value"))
        if bad and "cta_kind" not in problems:
            problems["cta_value"] = bad
        try:
            views = int(d.get("plan_views"))
        except (TypeError, ValueError):
            views = 0
        price = _plan_price(views)
        if price is None:
            problems["plan_views"] = "Pick one of the plans."
        media = request.FILES.get("media")
        if media:
            if not (media.content_type or "").startswith("image/"):
                problems["media"] = "Only photos can be used in an ad."
            elif media.size > AD_MAX_IMAGE_MB * 1024 * 1024:
                problems["media"] = f"Keep the photo under {AD_MAX_IMAGE_MB}MB."
        if problems:
            return invalid(problems)
        open_count = Ad.objects.filter(user=request.user, status=Ad.AdStatus.UNPAID).count()
        if open_count >= AD_MAX_OPEN:
            return err("too_many", "You have several ads waiting for payment. Pay or finish those first.", 429)
        ad = Ad.objects.create(user=request.user, business_name=business, text=text, media=media,
                               cta_kind=kind, cta_value=value, plan_views=views, amount=price)
        return Response(ad_json(ad, owner=True), status=201)


class AdDetailView(Base):
    """Edit your own ad while it is unpaid or in review. Live, finished and rejected ads are locked."""
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def patch(self, request, pk):
        from rest_framework.response import Response
        ad = Ad.objects.filter(pk=pk, user=request.user).select_related("user").first()
        if not ad:
            return err("not_found", "Ad not found.", 404)
        if ad.status not in (Ad.AdStatus.UNPAID, Ad.AdStatus.REVIEW):
            return err("locked", "This ad can't be edited any more.", 409)
        d = request.data
        problems = {}
        if "business" in d:
            ad.business_name = str(d.get("business", "")).strip()[:80]
            if not ad.business_name:
                problems["business"] = "Add your business or creator name."
        if "text" in d:
            ad.text = str(d.get("text", "")).strip()[:300]
            if not ad.text:
                problems["text"] = "Write your post."
        if "cta_kind" in d or "cta_value" in d:
            kind = str(d.get("cta_kind", ad.cta_kind)).strip()
            if kind not in ("none", "pheral", "call", "link"):
                problems["cta_kind"] = "Pick a button."
            else:
                value, bad = _clean_cta(kind, d.get("cta_value", ad.cta_value))
                if bad:
                    problems["cta_value"] = bad
                ad.cta_kind, ad.cta_value = kind, value
        # The plan can only change before payment (what was paid is what was bought).
        if "plan_views" in d and ad.status == Ad.AdStatus.UNPAID:
            try:
                views = int(d.get("plan_views"))
            except (TypeError, ValueError):
                views = 0
            price = _plan_price(views)
            if price is None:
                problems["plan_views"] = "Pick one of the plans."
            else:
                ad.plan_views, ad.amount = views, price
        media = request.FILES.get("media")
        if media:
            if not (media.content_type or "").startswith("image/"):
                problems["media"] = "Only photos can be used in an ad."
            elif media.size > AD_MAX_IMAGE_MB * 1024 * 1024:
                problems["media"] = f"Keep the photo under {AD_MAX_IMAGE_MB}MB."
            else:
                ad.media = media
        if d.get("remove_media") in (True, "true", "True", "1", 1) and not media:
            ad.media = None
        if problems:
            return invalid(problems)
        ad.save()
        return Response(ad_json(ad, owner=True))


class AdPayView(Base):
    """An unpaid ad: get a Flutterwave payment link to open in the in-app browser."""
    throttle_classes = [MoneyThrottle]

    def post(self, request, pk):
        from rest_framework.response import Response
        ad = Ad.objects.filter(pk=pk, user=request.user).first()
        if not ad:
            return err("not_found", "Ad not found.", 404)
        if ad.status != Ad.AdStatus.UNPAID:
            return err("not_payable", "This ad is not waiting for payment.")
        if not settings.FLW_SECRET_KEY:
            return err("unavailable", "Payments are not configured yet.", 503)
        ref = f"AD{ad.pk}-{uuid.uuid4().hex[:8].upper()}"
        try:
            body = requests.post(f"{core.FLW_API}/payments", headers=core._flw_headers(), timeout=20, json={
                "tx_ref": ref, "amount": float(ad.amount), "currency": "NGN",
                "redirect_url": request.build_absolute_uri("/api/v1/payments/done/"),
                "customer": {"email": request.user.email or f"{request.user.username}@pheral.app",
                             "name": request.user.display_name, "phonenumber": request.user.phone_number},
                "customizations": {"title": "Pheral ad", "description": f"{ad.plan_views:,} views"},
            }).json()
            link = body["data"]["link"]
        except Exception:
            logger.exception("Ad payment link failed (ad=%s)", ad.pk)
            return err("provider_error", "Couldn't start the payment. Try again.", 502)
        Ad.objects.filter(pk=ad.pk).update(tx_ref=ref)
        return Response({"reference": ref, "link": link, "amount": str(ad.amount)})


def go_live_if_paid(ad_id, flw_id):
    """Ask Flutterwave if this charge really succeeded, and start the ad. Safe to call twice."""
    try:
        body = requests.get(f"{core.FLW_API}/transactions/{flw_id}/verify", headers=core._flw_headers(), timeout=15).json()
    except (requests.RequestException, ValueError):
        return False
    if body.get("status") != "success":
        return False
    v = body.get("data") or {}
    try:
        paid = Decimal(str(v.get("amount", "0")))
    except InvalidOperation:
        return False
    with transaction.atomic():
        ad = Ad.objects.select_for_update().select_related("user").filter(pk=ad_id).first()
        if not ad:
            return False
        if ad.flw_tx_id == str(flw_id):
            return True
        if ad.status in (Ad.AdStatus.REVIEW, Ad.AdStatus.LIVE, Ad.AdStatus.FINISHED):
            logger.warning("Ad %s was paid twice (flw %s): refund the extra payment by hand", ad.pk, flw_id)
            return False
        ok = (
            v.get("status") == "successful" and v.get("currency") == "NGN" and paid >= ad.amount
            and str(v.get("tx_ref", "")).startswith(f"AD{ad.pk}-")
        )
        if not ok or ad.status != Ad.AdStatus.UNPAID:
            if ok:
                logger.warning("Ad %s paid (flw %s) but status is %s: needs a manual look", ad.pk, flw_id, ad.status)
            return False
        ad.status = Ad.AdStatus.REVIEW
        ad.flw_tx_id = str(flw_id)
        ad.pay_method = "card"
        ad.paid_at = timezone.now()
        ad.save(update_fields=["status", "flw_tx_id", "pay_method", "paid_at"])
        Notification.objects.create(user=ad.user, notification_type=Notification.NotificationType.SYSTEM,
                                    title="Payment received", body=f"{ad.business_name} is now being reviewed.", link="ads")
    return True


class AdPocketPayView(Base):
    """Pay for an unpaid ad from Pocket. Needs the Pocket PIN, like every money action."""
    throttle_classes = [MoneyThrottle]

    @requires_pin
    @idempotent
    def post(self, request, pk):
        from rest_framework.response import Response
        ad = Ad.objects.filter(pk=pk, user=request.user).first()
        if not ad:
            return err("not_found", "Ad not found.", 404)
        if ad.status != Ad.AdStatus.UNPAID:
            return err("not_payable", "This ad is not waiting for payment.")
        ngn = Currency.objects.filter(code__iexact="NGN", is_active=True).first()
        home = core.get_default_currency(request.user)
        if not ngn or (home and home.pk != ngn.pk):
            return err("currency_mismatch", "Ads are paid in naira. Pay by card instead.")
        txn, error = core._debit_wallet_for_bill(
            request.user, ad.amount, ngn, PheralTransaction.TransactionType.AD,
            description=f"Ad: {ad.business_name}", metadata={"product": "ad", "ad": ad.pk, "views": ad.plan_views})
        if error:
            return err("insufficient_balance", error, 402)
        try:
            with transaction.atomic():
                locked = Ad.objects.select_for_update().get(pk=ad.pk)
                if locked.status != Ad.AdStatus.UNPAID:
                    raise ValueError("ad no longer unpaid")
                locked.status = Ad.AdStatus.REVIEW
                locked.pay_method = "pocket"
                locked.pocket_ref = txn.reference
                locked.paid_at = timezone.now()
                locked.save(update_fields=["status", "pay_method", "pocket_ref", "paid_at"])
                txn.status = PheralTransaction.Status.COMPLETED
                txn.completed_at = timezone.now()
                txn.save(update_fields=["status", "completed_at"])
                Notification.objects.create(user=request.user, notification_type=Notification.NotificationType.SYSTEM,
                                            title="Payment received", body=f"{ad.business_name} is now being reviewed.", link="ads")
        except Exception:
            logger.exception("Ad %s Pocket payment failed after the debit (%s); refunding", ad.pk, txn.reference)
            core._refund_failed_bill(txn)
            return err("failed", "We couldn't finish that payment. You were not charged.", 500)
        return Response({"status": Ad.AdStatus.REVIEW, "reference": txn.reference}, status=201)


class AdVerifyView(Base):
    """After the browser closes: check our latest payment reference for this ad."""
    throttle_classes = [MoneyThrottle]

    def post(self, request, pk):
        from rest_framework.response import Response
        ad = Ad.objects.filter(pk=pk, user=request.user).first()
        if not ad:
            return err("not_found", "Ad not found.", 404)
        if ad.status == Ad.AdStatus.UNPAID and ad.tx_ref:
            try:
                r = requests.get(f"{core.FLW_API}/transactions/verify_by_reference", headers=core._flw_headers(),
                                 params={"tx_ref": ad.tx_ref}, timeout=15).json()
                tid = str((r.get("data") or {}).get("id") or "")
            except (requests.RequestException, ValueError):
                tid = ""
            if tid:
                go_live_if_paid(ad.pk, tid)
                ad.refresh_from_db()
        return Response({"status": ad.status})


def handle_flutterwave_charge(data):
    """Called by the webhook for charges whose reference starts with AD. Returns True if it was an ad."""
    ref = str(data.get("tx_ref") or "")
    m = re.match(r"^AD(\d+)-", ref)
    if not m:
        return False
    if data.get("status") == "successful" and data.get("id"):
        go_live_if_paid(int(m.group(1)), data["id"])
    return True


class AdFeedView(Base):
    """Live ads for the Updates tab. The ones that are furthest behind their paid views come first."""

    def get(self, request):
        from rest_framework.response import Response
        live = list(Ad.objects.filter(status=Ad.AdStatus.LIVE).exclude(user=request.user).select_related("user")[:60])
        random.shuffle(live)
        live.sort(key=lambda a: a.views_served / max(a.plan_views, 1))
        return Response({"results": [ad_json(a) for a in live[:3]]})


class AdViewedView(Base):
    """The app calls this when a card is shown. One view per person per ad every few hours, never your own."""

    def post(self, request, pk):
        from rest_framework.response import Response
        ad = Ad.objects.filter(pk=pk, status=Ad.AdStatus.LIVE).first()
        if not ad or ad.user_id == request.user.pk:
            return Response({"counted": False})
        key = f"adview:{ad.pk}:{request.user.pk}"
        if not cache.add(key, 1, VIEW_DEDUPE_SECONDS):
            return Response({"counted": False})
        Ad.objects.filter(pk=ad.pk, status=Ad.AdStatus.LIVE).update(views_served=F("views_served") + 1)
        ad.refresh_from_db(fields=["views_served", "status"])
        if ad.views_served >= ad.plan_views and ad.status == Ad.AdStatus.LIVE:
            done = Ad.objects.filter(pk=ad.pk, status=Ad.AdStatus.LIVE).update(
                status=Ad.AdStatus.FINISHED, finished_at=timezone.now())
            if done:
                Notification.objects.create(
                    user=ad.user, notification_type=Notification.NotificationType.SYSTEM, title="Your ad finished",
                    body=f"{ad.business_name} reached {ad.plan_views:,} views.", link="ads")
        return Response({"counted": True})


class AdClickedView(Base):
    def post(self, request, pk):
        from rest_framework.response import Response
        Ad.objects.filter(pk=pk, status=Ad.AdStatus.LIVE).exclude(user=request.user).update(clicks=F("clicks") + 1)
        return Response({"ok": True})


def refund_ad(ad):
    """Gives the money back through Flutterwave. Returns (ok, note). Never raises."""
    if not ad.flw_tx_id:
        return False, "no payment to refund"
    try:
        body = requests.post(f"{core.FLW_API}/transactions/{ad.flw_tx_id}/refund", headers=core._flw_headers(),
                             json={"amount": float(ad.amount)}, timeout=20).json()
    except (requests.RequestException, ValueError):
        logger.exception("Ad %s refund request failed", ad.pk)
        return False, "refund request failed: do it in the Flutterwave dashboard"
    if body.get("status") == "success":
        return True, ""
    logger.warning("Ad %s refund refused: %s", ad.pk, body)
    return False, ("refund refused: " + str(body.get("message", ""))[:120]).strip()


def refund_ad_to_pocket(ad):
    """Puts the money back into the advertiser's Pocket. Returns (ok, note). Never raises."""
    try:
        with transaction.atomic():
            txn = PheralTransaction.objects.select_for_update().filter(reference=ad.pocket_ref).first()
            if not txn or txn.status != PheralTransaction.Status.COMPLETED:
                return False, "Pocket payment not found or already reversed"
            wallet = Wallet.objects.select_for_update().get(pk=txn.sender_wallet_id)
            before = wallet.balance
            wallet.balance += txn.amount
            wallet.save(update_fields=["balance", "updated_at"])
            txn.status = PheralTransaction.Status.REVERSED
            txn.save(update_fields=["status"])
            LedgerEntry.objects.create(
                transaction=txn, wallet=wallet, entry_type=LedgerEntry.EntryType.CREDIT, amount=txn.amount,
                balance_before=before, balance_after=wallet.balance, description="Ad refunded")
        return True, ""
    except Exception:
        logger.exception("Ad %s Pocket refund failed", ad.pk)
        return False, "Pocket refund failed"


def approve_ad(ad):
    """Staff approve a paid ad: it goes live and the payment is counted as revenue."""
    with transaction.atomic():
        ad = Ad.objects.select_for_update().select_related("user").get(pk=ad.pk)
        if ad.status != Ad.AdStatus.REVIEW:
            return False
        ad.status = Ad.AdStatus.LIVE
        ad.approved_at = timezone.now()
        ad.reject_reason = ""
        ad.save(update_fields=["status", "approved_at", "reject_reason"])
        ngn = Currency.objects.filter(code__iexact="NGN").first()
        if ngn:
            RevenueRecord.objects.create(user=ad.user, revenue_type=RevenueRecord.RevenueType.SPONSORED_POST,
                                         amount=ad.amount, currency=ngn, description=f"Ad {ad.pk}: {ad.plan_views:,} views",
                                         transaction=PheralTransaction.objects.filter(reference=ad.pocket_ref).first() if ad.pocket_ref else None,
                                         metadata={"ad": ad.pk, "flw_tx_id": ad.flw_tx_id, "pocket_ref": ad.pocket_ref})
        Notification.objects.create(user=ad.user, notification_type=Notification.NotificationType.SYSTEM,
                                    title="Your ad is live", body=f"{ad.business_name} is now showing in Updates.", link="ads")
    return True


def reject_ad(ad):
    """Staff reject an ad. A paid ad is refunded. Returns (rejected, refund_ok, note)."""
    with transaction.atomic():
        ad = Ad.objects.select_for_update().select_related("user").get(pk=ad.pk)
        if ad.status not in (Ad.AdStatus.REVIEW, Ad.AdStatus.UNPAID) or ad.refunded_at:
            return False, True, ""
        was_paid = ad.status == Ad.AdStatus.REVIEW
        ok, note = True, ""
        if was_paid:
            ok, note = refund_ad_to_pocket(ad) if ad.pay_method == "pocket" else refund_ad(ad)
            if ok:
                ad.refunded_at = timezone.now()
            else:
                ad.refund_note = ("REFUND NEEDED: " + note)[:200]
        ad.status = Ad.AdStatus.REJECTED
        ad.reject_reason = ad.reject_reason or "This ad doesn't fit our rules."
        ad.save(update_fields=["status", "reject_reason", "refunded_at", "refund_note"])
        body = ad.reject_reason + ((f" Your {ad.amount:,.0f} naira was returned to your Pocket." if ad.pay_method == "pocket" else f" Your {ad.amount:,.0f} naira is being refunded.") if was_paid else "")
        Notification.objects.create(user=ad.user, notification_type=Notification.NotificationType.SYSTEM,
                                    title="Your ad wasn't approved", body=body, link="ads")
    return True, ok, note


urlpatterns = [
    path("ads/plans/", AdPlansView.as_view()),
    path("ads/", AdsView.as_view()),
    path("ads/feed/", AdFeedView.as_view()),
    path("ads/<int:pk>/", AdDetailView.as_view()),
    path("ads/<int:pk>/pay/", AdPayView.as_view()),
    path("ads/<int:pk>/pay-pocket/", AdPocketPayView.as_view()),
    path("ads/<int:pk>/verify/", AdVerifyView.as_view()),
    path("ads/<int:pk>/viewed/", AdViewedView.as_view()),
    path("ads/<int:pk>/clicked/", AdClickedView.as_view()),
]
