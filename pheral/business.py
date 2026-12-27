"""
Business accounts: a company, brand or organisation profile with a small catalogue, created from a
normal Pheral account. Customers find the business, read its catalogue and chat with the owner.

Pheral is a messaging app, not a bank. There is no checkout or escrow here: payment happens between the
two people, for example with Pocket inside the chat. The "verified" tick is set by staff only.

  GET    /business/categories/      list of categories
  GET    /business/?q=&category=    directory (active businesses, verified first)
  POST   /business/                 create my business (one per person)
  GET    /business/me/              my business (or {"business": null})
  PATCH  /business/me/              change it (logo as a file, remove_logo=true to drop it)
  DELETE /business/me/              delete it and its catalogue
  GET    /business/<id>/            public profile with its available items
  GET    /business/me/items/        my catalogue (all items)
  POST   /business/me/items/        add an item (photo as a file)
  PATCH  /business/me/items/<id>/   change an item
  DELETE /business/me/items/<id>/   remove an item
"""
import logging
from decimal import Decimal, InvalidOperation

from django.db.models import Count, Q
from django.urls import path
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from .api import Base, err, invalid, qint, user_brief
from .guards import blocked_between, blocked_ids
from .models import BusinessItem, BusinessProfile

logger = logging.getLogger("pheral")

CATEGORIES = [
    ("food", "Food and drinks"), ("fashion", "Fashion"), ("beauty", "Beauty and care"), ("electronics", "Phones and electronics"),
    ("services", "Services"), ("education", "Education"), ("health", "Health"), ("home", "Home and living"),
    ("auto", "Cars and transport"), ("agriculture", "Farming"), ("events", "Events and entertainment"), ("other", "Other"),
]
CATEGORY_KEYS = {k for k, _ in CATEGORIES}
MAX_ITEMS = 100
MAX_IMAGE_MB = 8
MAX_PRICE = Decimal("100000000")
DEFAULT_PAGE = 30


def _url(f):
    try:
        return f.url if f else None
    except Exception:
        return None


def business_json(b, with_items=False, owner=False):
    data = {
        "id": b.pk, "name": b.name, "category": b.category, "description": b.description, "address": b.address,
        "phone": b.phone, "hours": b.hours, "logo": _url(b.logo), "verified": b.is_verified,
        "owner": user_brief(b.owner),
    }
    if owner:
        data.update({"active": b.is_active, "created_at": b.created_at.isoformat()})
    if with_items:
        qs = b.items.all() if owner else b.items.filter(is_available=True)
        data["items"] = [item_json(i) for i in qs[:MAX_ITEMS]]
    return data


def item_json(i):
    return {
        "id": i.pk, "name": i.name, "description": i.description,
        "price": None if i.price is None else str(i.price), "currency": i.currency_code,
        "photo": _url(i.photo), "available": i.is_available,
    }


def _check_image(f, problems, field):
    if f is None:
        return
    if not (f.content_type or "").startswith("image/"):
        problems[field] = "Only photos can be used here."
    elif f.size > MAX_IMAGE_MB * 1024 * 1024:
        problems[field] = f"Keep the photo under {MAX_IMAGE_MB}MB."


def _clean_phone(value):
    digits = "".join(c for c in str(value or "") if c.isdigit() or c == "+")
    return digits[:20]


def _text(d, key, limit):
    return str(d.get(key, "") or "").strip()[:limit]


def _mine(user):
    try:
        return user.business
    except BusinessProfile.DoesNotExist:
        return None


class CategoriesView(Base):
    def get(self, request):
        return Response({"results": [{"key": k, "name": n} for k, n in CATEGORIES]})


class BusinessesView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        qs = BusinessProfile.objects.filter(is_active=True).select_related("owner").exclude(owner_id__in=blocked_ids(request.user))
        q = request.query_params.get("q", "").strip()[:60]
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q) | Q(owner__username__icontains=q))
        cat = request.query_params.get("category", "").strip()
        if cat in CATEGORY_KEYS:
            qs = qs.filter(category=cat)
        limit = min(qint(request, "limit") or DEFAULT_PAGE, 60)
        offset = max(qint(request, "offset") or 0, 0)
        rows = list(qs.order_by("-is_verified", "-created_at")[offset:offset + limit])
        return Response({"results": [business_json(b) for b in rows]})

    def post(self, request):
        if _mine(request.user) is not None:
            return err("exists", "You already have a business profile.", 409)
        d = request.data
        name = _text(d, "name", 80)
        category = _text(d, "category", 20) or "other"
        problems = {}
        if len(name) < 2:
            problems["name"] = "Add your business name."
        if category not in CATEGORY_KEYS:
            problems["category"] = "Pick a category."
        logo = request.FILES.get("logo")
        _check_image(logo, problems, "logo")
        if problems:
            return invalid(problems)
        b = BusinessProfile.objects.create(
            owner=request.user, name=name, category=category, description=_text(d, "description", 500),
            address=_text(d, "address", 160), phone=_clean_phone(d.get("phone")), hours=_text(d, "hours", 120), logo=logo,
        )
        return Response(business_json(b, with_items=True, owner=True), status=201)


class MyBusinessView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        b = _mine(request.user)
        return Response({"business": None if b is None else business_json(b, with_items=True, owner=True)})

    def patch(self, request):
        b = _mine(request.user)
        if b is None:
            return err("not_found", "You don't have a business profile yet.", 404)
        d = request.data
        problems = {}
        if "name" in d:
            name = _text(d, "name", 80)
            if len(name) < 2:
                problems["name"] = "Add your business name."
            else:
                b.name = name
        if "category" in d:
            cat = _text(d, "category", 20)
            if cat not in CATEGORY_KEYS:
                problems["category"] = "Pick a category."
            else:
                b.category = cat
        logo = request.FILES.get("logo")
        _check_image(logo, problems, "logo")
        if problems:
            return invalid(problems)
        if "description" in d:
            b.description = _text(d, "description", 500)
        if "address" in d:
            b.address = _text(d, "address", 160)
        if "phone" in d:
            b.phone = _clean_phone(d.get("phone"))
        if "hours" in d:
            b.hours = _text(d, "hours", 120)
        if logo is not None:
            b.logo = logo
        elif str(d.get("remove_logo", "")).lower() in ("true", "1"):
            b.logo = None
        b.save()
        return Response(business_json(b, with_items=True, owner=True))

    def delete(self, request):
        b = _mine(request.user)
        if b is not None:
            b.delete()
        return Response(status=204)


class BusinessDetailView(Base):
    def get(self, request, pk):
        b = BusinessProfile.objects.filter(pk=pk).select_related("owner").first()
        if b is None or (not b.is_active and b.owner_id != request.user.pk):
            return err("not_found", "We couldn't find that business.", 404)
        if b.owner_id != request.user.pk and blocked_between(request.user, b.owner):
            return err("not_found", "We couldn't find that business.", 404)
        return Response(business_json(b, with_items=True, owner=b.owner_id == request.user.pk))


class MyItemsView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        b = _mine(request.user)
        if b is None:
            return err("not_found", "Create your business profile first.", 404)
        return Response({"results": [item_json(i) for i in b.items.all()[:MAX_ITEMS]]})

    def post(self, request):
        b = _mine(request.user)
        if b is None:
            return err("not_found", "Create your business profile first.", 404)
        if b.items.count() >= MAX_ITEMS:
            return err("too_many", f"You can list up to {MAX_ITEMS} items.", 429)
        d = request.data
        problems = {}
        name = _text(d, "name", 80)
        if not name:
            problems["name"] = "Add a name."
        price, bad = _clean_price(d.get("price"))
        if bad:
            problems["price"] = bad
        photo = request.FILES.get("photo")
        _check_image(photo, problems, "photo")
        if problems:
            return invalid(problems)
        item = BusinessItem.objects.create(
            business=b, name=name, description=_text(d, "description", 400), price=price, photo=photo,
            position=b.items.count(),
        )
        return Response(item_json(item), status=201)


def _clean_price(value):
    """(price or None, problem). Empty means "ask for the price"."""
    if value is None or str(value).strip() == "":
        return None, None
    try:
        p = Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        return None, "Enter a valid price."
    if p < 0 or p > MAX_PRICE or not p.is_finite():
        return None, "Enter a valid price."
    return p.quantize(Decimal("0.01")), None


class MyItemDetailView(Base):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def _item(self, request, pk):
        b = _mine(request.user)
        return None if b is None else b.items.filter(pk=pk).first()

    def patch(self, request, pk):
        item = self._item(request, pk)
        if item is None:
            return err("not_found", "We couldn't find that item.", 404)
        d = request.data
        problems = {}
        if "name" in d:
            name = _text(d, "name", 80)
            if not name:
                problems["name"] = "Add a name."
            else:
                item.name = name
        if "price" in d:
            price, bad = _clean_price(d.get("price"))
            if bad:
                problems["price"] = bad
            else:
                item.price = price
        photo = request.FILES.get("photo")
        _check_image(photo, problems, "photo")
        if problems:
            return invalid(problems)
        if "description" in d:
            item.description = _text(d, "description", 400)
        if "available" in d:
            item.is_available = str(d.get("available")).lower() in ("true", "1")
        if photo is not None:
            item.photo = photo
        elif str(d.get("remove_photo", "")).lower() in ("true", "1"):
            item.photo = None
        item.save()
        return Response(item_json(item))

    def delete(self, request, pk):
        item = self._item(request, pk)
        if item is not None:
            item.delete()
        return Response(status=204)


urlpatterns = [
    path("business/categories/", CategoriesView.as_view()),
    path("business/", BusinessesView.as_view()),
    path("business/me/", MyBusinessView.as_view()),
    path("business/me/items/", MyItemsView.as_view()),
    path("business/me/items/<int:pk>/", MyItemDetailView.as_view()),
    path("business/<int:pk>/", BusinessDetailView.as_view()),
]
