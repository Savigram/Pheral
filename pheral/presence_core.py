"""Who is online right now. Kept in the cache, so it costs no database writes while people chat.

The phone keeps a live connection open while the app is on screen and sends a small heartbeat every
30 seconds. "Online" simply means a heartbeat arrived within the last 90 seconds.
"""
from django.core.cache import cache
from django.utils import timezone

ONLINE_TTL = 90


def _key(user_id):
    return f"online:{user_id}"


def mark_online(user_id):
    cache.set(_key(user_id), 1, ONLINE_TTL)


def mark_offline(user_id):
    cache.delete(_key(user_id))


def is_online(user_id):
    return bool(cache.get(_key(user_id)))


def touch_last_seen(user_id):
    from .models import User
    User.objects.filter(pk=user_id).update(last_seen=timezone.now())
