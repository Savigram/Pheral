"""Small helpers shared by the chat code and the new feature views (Star badge, disappearing messages).

Imports only models, so consumers.py and api.py can both use it without a circular import.
"""
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .models import Message, PheralStar

DISAPPEAR_CHOICES = (0, 86400, 7 * 86400, 90 * 86400)       # off, 24 hours, 7 days, 90 days


def star_price_ngn():
    """What one month of Star costs in naira. Set STAR_PRICE_NGN on Render (about one US dollar)."""
    return getattr(settings, "STAR_PRICE_NGN", 1500)


def star_user_ids():
    """Set of user ids with an active Star. Cached for a minute so lists of people stay one query."""
    ids = cache.get("star_ids")
    if ids is None:
        ids = set(PheralStar.objects.filter(expires_at__gt=timezone.now()).values_list("user_id", flat=True))
        cache.set("star_ids", ids, 60)
    return ids


def forget_star_cache():
    cache.delete("star_ids")


def is_star(user_id):
    return user_id in star_user_ids()


def purge_expired_messages(force=False):
    """Delete (for everyone) messages whose timer ran out. Runs at most every 20 seconds unless forced.

    They become the same "deleted" tombstones as a manual delete, so phones remove them on their next
    catch-up. Cloudinary files are left in place; a clean-up job can remove them later.
    """
    if not force and not cache.add("purge_expired_lock", 1, 20):
        return 0
    return Message.objects.filter(expires_at__lte=timezone.now(), is_deleted=False).update(
        is_deleted=True, content="")