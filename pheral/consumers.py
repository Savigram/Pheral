import asyncio
import json
import logging
import os

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from .models import Conversation, ConversationParticipant, Message, MessageRead
from .geo import state_slug
from .star_core import star_user_ids

logger = logging.getLogger("pheral")


# ----------------------------------------------------------------
# Shared helpers
# ----------------------------------------------------------------

_PREVIEWS = {
    "image": "📷 Photo",
    "video": "🎥 Video",
    "voice": "🎤 Voice message",
    "file": "📄 Document",
    "payment": "💸 Payment",
    "hire": "💼 Hire request",
    "request": "💸 Payment request",
    "collection": "👥 Collection",
    "poll": "📊 Poll",
    "withdrawal": "💸 Withdrawal request",
}


def _payment_summary(message):
    """Amount, currency and reference of a payment message, so an app can draw the payment card
    without a second request. None for ordinary messages."""
    if not message.transaction_id:
        return None
    try:
        t = message.transaction
        return {"reference": t.reference, "type": t.transaction_type, "status": t.status,
                "amount": str(t.amount), "fee": str(t.fee), "currency": t.currency.code, "symbol": t.currency.symbol,
                "description": t.description or ""}
    except Exception:
        logger.exception("Could not summarise payment for message %s", message.pk)
        return None


def _request_summary(message):
    """State of a payment-request card, read fresh each time so a paid request shows as paid."""
    if message.message_type != "request":
        return None
    try:
        r = message.payment_request
    except Exception:
        return None
    return {"id": r.pk, "status": r.status, "amount": str(r.amount), "currency": r.currency.code,
            "symbol": r.currency.symbol, "note": r.note, "requester_id": r.requester_id, "payer_id": r.payer_id}


def _collection_summary(message):
    """Progress of a group collection card (totals only; the paid list has its own endpoint)."""
    if message.message_type != "collection":
        return None
    try:
        col = message.collection
        from django.db.models import Count, Sum
        agg = col.payments.aggregate(total=Sum("amount"), people=Count("user", distinct=True))
        members = col.conversation.participants.count()
        return {"id": col.pk, "title": col.title, "status": col.status,
                "amount_each": str(col.amount_each) if col.amount_each is not None else None,
                "target": str(col.target) if col.target is not None else None,
                "currency": col.currency.code, "symbol": col.currency.symbol,
                "deadline": col.deadline.isoformat() if col.deadline else None,
                "collected": str(agg["total"] or 0), "paid_count": agg["people"] or 0, "member_count": members,
                "creator_id": col.creator_id}
    except Exception:
        logger.exception("Could not summarise collection for message %s", message.pk)
        return None


def _poll_summary(message):
    """Question, options and counts of a poll card. My own vote is not here (this JSON is the same for
    everyone); the app asks GET /polls/<id>/ for that."""
    if message.message_type != "poll":
        return None
    try:
        poll = message.poll
        from django.db.models import Count
        counts = dict(poll.votes.values_list("option_id").annotate(c=Count("id")))
        voters = poll.votes.values("user").distinct().count()
        closed = poll.is_closed or (poll.closes_at is not None and poll.closes_at <= timezone.now())
        return {"id": poll.pk, "question": poll.question, "multiple": poll.multiple, "closed": closed,
                "closes_at": poll.closes_at.isoformat() if poll.closes_at else None,
                "options": [{"id": o.pk, "text": o.text, "votes": counts.get(o.pk, 0)} for o in poll.options.all()],
                "voters": voters, "member_count": poll.conversation.participants.count(),
                "creator_id": poll.creator_id}
    except Exception:
        logger.exception("Could not summarise poll for message %s", message.pk)
        return None


def _withdrawal_summary(message):
    """State of a group withdrawal request card. Read fresh each time, so an approved one shows as paid."""
    if message.message_type != "withdrawal":
        return None
    try:
        r = message.withdrawal
        ledger = r.conversation.group_ledger
        return {"id": r.pk, "status": r.status, "amount": str(r.amount), "symbol": ledger.currency.symbol,
                "currency": ledger.currency.code, "note": r.note, "required": r.required,
                "requester_id": r.requester_id, "requester_username": r.requester.username,
                "approver_ids": list(r.approvals.values_list("user_id", flat=True))}
    except Exception:
        logger.exception("Could not summarise withdrawal for message %s", message.pk)
        return None


def reaction_summary(message):
    """[{"emoji", "count", "user_ids"}]. Uses prefetch_related("reactions") when the caller did it."""
    grouped = {}
    for r in message.reactions.all():
        grouped.setdefault(r.emoji, []).append(r.user_id)
    return [{"emoji": e, "count": len(ids), "user_ids": ids} for e, ids in grouped.items()]


def _status_reply(message):
    """The status this message answers (a small snapshot), or None."""
    link = getattr(message, "status_link", None)
    if link is None:
        return None
    return {"id": link.status_id or 0, "owner_id": link.owner_id, "kind": link.kind,
            "preview": link.preview, "thumb": link.thumb}


def serialize_message(message):
    """
    The ONE place a Message becomes the JSON the browser expects.
    Sync-only (touches the ORM). Used by the consumer and by HTTP views.
    """
    sender = message.sender
    reply_to = message.reply_to

    attachment_url, file_name = "", ""
    if message.attachment:
        try:
            attachment_url = message.attachment.url
            # CloudinaryResource has no .name: a file message carries its name in content, else use the public id.
            file_name = (message.content or "").strip() if message.message_type == "file" else ""
            if not file_name:
                file_name = os.path.basename(str(getattr(message.attachment, "public_id", "") or "")) or "Document"
        except Exception:
            logger.exception("Could not resolve attachment url for message %s", message.pk)

    receipt_url = ""
    try:
        receipt = getattr(message, "receipt", None)
        if receipt is not None:
            receipt_url = reverse("receipt_detail", args=[receipt.reference])
    except Exception:
        pass

    reply_preview = reply_sender = reply_sender_id = None
    if reply_to:
        reply_preview = _PREVIEWS.get(reply_to.message_type) or (reply_to.content or "")[:80]
        if reply_to.sender:
            reply_sender = reply_to.sender.first_name or reply_to.sender.username
            reply_sender_id = reply_to.sender_id

    return {
        "id": message.id,
        "sender_id": message.sender_id,
        "sender_username": sender.username if sender else "",
        "sender_first_name": sender.first_name if sender else "",
        "message_type": message.message_type,
        "content": message.content or "",
        "attachment_url": attachment_url,
        "file_name": file_name,
        "receipt_url": receipt_url,
        "created_at": timezone.localtime(message.created_at).strftime("%I:%M %p").lstrip("0"),
        "reply_to_id": reply_to.id if reply_to else None,
        "reply_to_preview": reply_preview,
        "reply_to_sender": reply_sender,
        "reply_to_sender_id": reply_sender_id,
        "created_iso": message.created_at.isoformat(),
        "client_id": getattr(message, "client_id", "") or "",
        "payment": _payment_summary(message),
        "request": _request_summary(message),
        "collection": _collection_summary(message),
        "poll": _poll_summary(message),
        "withdrawal": _withdrawal_summary(message),
        "reactions": reaction_summary(message),
        "expires_iso": message.expires_at.isoformat() if message.expires_at else None,
        "sender_star": message.sender_id in star_user_ids() if message.sender_id else False,
        "status_reply": _status_reply(message),
        "edited": bool(getattr(message, "edited_at", None)),
    }


def broadcast_message(message):
    """
    Call from any sync Django view after saving a Message. Prefer views.push_message(),
    which defers this until the surrounding DB transaction has committed.
    """
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        payload = serialize_message(message)
        async_to_sync(layer.group_send)(
            f"chat_{message.conversation_id}",
            {"type": "chat_message_event", **payload},
        )
        notify_inboxes(message.conversation_id, payload)
    except Exception:
        logger.exception("broadcast_message failed for message %s", message.pk)


def prepare_broadcast(message):
    """Does the database part of a broadcast on the caller's own connection (cheap), so the thread that
    sends it needs no database connection of its own (opening one is the slow part)."""
    payload = serialize_message(message)
    user_ids = list(ConversationParticipant.objects.filter(conversation_id=message.conversation_id)
                    .values_list("user_id", flat=True))
    return message.conversation_id, payload, user_ids


def send_prepared(conversation_id, payload, user_ids):
    """Sends a prepared broadcast to the open chat and to every participant's inbox. No database use."""
    layer = get_channel_layer()
    if layer is None:
        return
    async def send_all():
        # One round of sends at the same time. Several separate async_to_sync calls would each wait for
        # the last one, and from a plain thread each would open its own Redis connection.
        sends = [layer.group_send(f"chat_{conversation_id}", {"type": "chat_message_event", **payload})]
        sends += [
            layer.group_send(inbox_group(user_id),
                             {"type": "inbox_event", "conversation_id": conversation_id, "message": payload,
                              "small": len(user_ids) <= LIVE_SMALL_CHAT_LIMIT})
            for user_id in user_ids
        ]
        results = await asyncio.gather(*sends, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                logger.error("group_send failed for conversation %s: %r", conversation_id, r)

    try:
        async_to_sync(send_all)()
    except Exception:
        logger.exception("send_prepared failed for conversation %s", conversation_id)


def inbox_group(user_id):
    return f"inbox_{user_id}"


def notify_inboxes(conversation_id, payload):
    """
    Tell every participant's inbox socket (the mobile app's chat list) that a message arrived,
    even when they don't have that chat open. Sync-only (touches the ORM).
    """
    layer = get_channel_layer()
    if layer is None:
        return
    user_ids = ConversationParticipant.objects.filter(conversation_id=conversation_id).values_list("user_id", flat=True)
    for user_id in user_ids:
        async_to_sync(layer.group_send)(
            inbox_group(user_id),
            {"type": "inbox_event", "conversation_id": conversation_id, "message": payload},
        )


def broadcast_reaction(message):
    """Live update after someone reacts or removes a reaction. Sync-only; call after the DB write."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        payload = {"message_id": message.pk, "conversation_id": message.conversation_id,
                   "reactions": reaction_summary(message)}
        async_to_sync(layer.group_send)(f"chat_{message.conversation_id}", {"type": "reaction_event", **payload})
        user_ids = ConversationParticipant.objects.filter(conversation_id=message.conversation_id).values_list("user_id", flat=True)
        for user_id in user_ids:
            async_to_sync(layer.group_send)(inbox_group(user_id), {"type": "inbox_reaction_event", **payload})
    except Exception:
        logger.exception("broadcast_reaction failed")


def broadcast_disappear(conversation_id, seconds, by_user_id):
    """Tell everyone in the chat the disappearing-message timer changed. Sync-only."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        user_ids = ConversationParticipant.objects.filter(conversation_id=conversation_id).values_list("user_id", flat=True)
        for user_id in user_ids:
            async_to_sync(layer.group_send)(
                inbox_group(user_id),
                {"type": "inbox_disappear_event", "conversation_id": conversation_id,
                 "seconds": seconds, "by_user_id": by_user_id})
    except Exception:
        logger.exception("broadcast_disappear failed")


def broadcast_read(conversation_id, reader_id, message_id):
    """Tell the sender's open tabs their messages were read (live double ticks)."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(
            f"chat_{conversation_id}",
            {"type": "read_receipt_event", "message_id": message_id, "reader_id": reader_id},
        )
    except Exception:
        logger.exception("broadcast_read failed")
    notify_inbox_read(conversation_id, reader_id, message_id)


# Read ticks and typing only matter in small chats. Past this many people a group stays quiet,
# so one message in a 200 person group never becomes 200 live events.
LIVE_SMALL_CHAT_LIMIT = 30


def notify_inbox_read(conversation_id, reader_id, message_id):
    """Tell the other people's app sockets that reader_id has read up to message_id. Sync-only."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        ids = list(
            ConversationParticipant.objects.filter(conversation_id=conversation_id)
            .exclude(user_id=reader_id).values_list("user_id", flat=True)[: LIVE_SMALL_CHAT_LIMIT + 1]
        )
        if len(ids) > LIVE_SMALL_CHAT_LIMIT:
            return
        for user_id in ids:
            async_to_sync(layer.group_send)(
                inbox_group(user_id),
                {"type": "inbox_read_event", "conversation_id": conversation_id,
                 "reader_id": reader_id, "message_id": message_id},
            )
    except Exception:
        logger.exception("notify_inbox_read failed")


def notify_inbox_delivered(conversation_id, receiver_id):
    """Tell the other people's app sockets that receiver_id's phone now has their messages. Sync-only."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        ids = list(
            ConversationParticipant.objects.filter(conversation_id=conversation_id)
            .exclude(user_id=receiver_id).values_list("user_id", flat=True)[: LIVE_SMALL_CHAT_LIMIT + 1]
        )
        if len(ids) > LIVE_SMALL_CHAT_LIMIT:
            return
        for user_id in ids:
            async_to_sync(layer.group_send)(
                inbox_group(user_id),
                {"type": "inbox_delivered_event", "conversation_id": conversation_id, "receiver_id": receiver_id},
            )
    except Exception:
        logger.exception("notify_inbox_delivered failed")


def notify_presence(user_id, online):
    """
    Tell the people this user has a direct chat with, and who are online right now, that they came online or
    went offline, so the "online" line in the chat header changes at once instead of at the next check.
    Nothing goes out if this user hides their status, and never to someone who hides theirs or is blocked.
    Sync-only (touches the ORM).
    """
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        from . import presence_core
        from .models import Block, User
        me = User.objects.filter(pk=user_id).values("username", "hide_presence", "last_seen").first()
        if not me or me["hide_presence"]:
            return
        conv_ids = ConversationParticipant.objects.filter(
            user_id=user_id, conversation__conversation_type=Conversation.ConversationType.DIRECT,
            conversation__is_active=True).values_list("conversation_id", flat=True)
        peers = list(ConversationParticipant.objects.filter(conversation_id__in=list(conv_ids))
                     .exclude(user_id=user_id).filter(user__hide_presence=False)
                     .values_list("user_id", flat=True).distinct()[:200])
        peers = [p for p in peers if presence_core.is_online(p)]
        if not peers:
            return
        blocked = set()
        for a, b in Block.objects.filter(Q(blocker_id=user_id, blocked_id__in=peers) | Q(blocked_id=user_id, blocker_id__in=peers)).values_list("blocker_id", "blocked_id"):
            blocked.add(a)
            blocked.add(b)
        seen = me["last_seen"].isoformat() if me["last_seen"] else None
        for p in peers:
            if p in blocked:
                continue
            async_to_sync(layer.group_send)(
                inbox_group(p),
                {"type": "inbox_presence_event", "username": me["username"], "online": bool(online), "last_seen": seen},
            )
    except Exception:
        logger.exception("notify_presence failed")


# ----------------------------------------------------------------
# Consumer
# ----------------------------------------------------------------

class ChatConsumer(AsyncWebsocketConsumer):
    """
    Inbound client events: chat_message, typing, read_receipt.
    Text goes over the socket. Files / voice notes / payments are saved by HTTP
    views, which call broadcast_message().

    connect() accepts first and validates afterwards so a slow DB can never leave
    the browser stuck "handshaking". Close codes: 4001 not logged in, 4003 not a
    participant (the page does not retry on >= 4000), 1011 transient (page retries).
    """

    async def connect(self):
        self.user_id = None
        self.username = ""
        self.joined = False
        self.conversation_id = int(self.scope["url_route"]["kwargs"]["conversation_id"])
        self.group_name = f"chat_{self.conversation_id}"

        await self.accept()

        user = self.scope.get("user")
        if user is None or not user.is_authenticated:
            await self.close(code=4001)
            return

        try:
            allowed = await self.user_is_participant(user.id, self.conversation_id)
        except Exception:
            logger.exception("Participant check failed")
            await self.close(code=3011)
            return

        if not allowed:
            await self.close(code=4003)
            return

        self.user_id = user.id
        self.username = user.username
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        self.joined = True

    async def disconnect(self, close_code):
        if not self.joined:
            return
        self.joined = False
        try:
            await self.channel_layer.group_send(
                self.group_name,
                {"type": "typing_event", "user_id": self.user_id, "username": self.username, "typing": False},
            )
        except Exception:
            pass
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if not self.joined or not text_data:
            return
        try:
            data = json.loads(text_data)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return

        try:
            kind = data.get("type")
            if kind == "chat_message":
                await self.handle_chat_message(data)
            elif kind == "typing":
                await self.handle_typing(data)
            elif kind == "read_receipt":
                await self.handle_read_receipt(data)
        except Exception:
            logger.exception("Error handling websocket event %r", data.get("type"))

    # ---------------- inbound ----------------

    async def handle_chat_message(self, data):
        content = (data.get("content") or "").strip()
        if not content:
            return

        payload = await self.create_message(
            self.user_id, self.conversation_id, content, data.get("reply_to")
        )
        if payload is None:
            return

        await self.channel_layer.group_send(
            self.group_name, {"type": "chat_message_event", **payload}
        )
        await self.fan_out_to_inboxes(payload)

    async def handle_typing(self, data):
        await self.channel_layer.group_send(
            self.group_name,
            {
                "type": "typing_event",
                "user_id": self.user_id,
                "username": self.username,
                "typing": bool(data.get("typing")),
            },
        )

    async def handle_read_receipt(self, data):
        try:
            message_id = int(data.get("message_id"))
        except (TypeError, ValueError):
            return

        valid = await self.mark_read(message_id, self.user_id)
        if not valid:
            return

        # Always broadcast: reading N means everything up to N is read, and the
        # sender may have missed an earlier receipt.
        await self.channel_layer.group_send(
            self.group_name,
            {"type": "read_receipt_event", "message_id": message_id, "reader_id": self.user_id},
        )

    # ---------------- outbound (one handler per group_send "type") ----------------

    async def chat_message_event(self, event):
        await self.send(text_data=json.dumps(event))

    async def typing_event(self, event):
        if event.get("user_id") == self.user_id:
            return
        await self.send(text_data=json.dumps(event))

    async def read_receipt_event(self, event):
        if event.get("reader_id") == self.user_id:
            return
        await self.send(text_data=json.dumps(event))

    async def reaction_event(self, event):
        await self.send(text_data=json.dumps(event))

    # ---------------- DB ----------------

    @database_sync_to_async
    def fan_out_to_inboxes(self, payload):
        try:
            notify_inboxes(self.conversation_id, payload)
        except Exception:
            logger.exception("Could not notify inboxes for conversation %s", self.conversation_id)

    @database_sync_to_async
    def user_is_participant(self, user_id, conversation_id):
        return ConversationParticipant.objects.filter(
            conversation_id=conversation_id, user_id=user_id
        ).exists()

    @database_sync_to_async
    def create_message(self, user_id, conversation_id, content, reply_to_id):
        try:
            conversation = Conversation.objects.get(pk=conversation_id, is_active=True)
        except Conversation.DoesNotExist:
            return None
        if conversation.only_admins_post and not ConversationParticipant.objects.filter(
                conversation=conversation, user_id=user_id, is_admin=True).exists():
            return None

        reply_to = None
        if reply_to_id:
            reply_to = (
                Message.objects.filter(pk=reply_to_id, conversation=conversation, is_deleted=False)
                .select_related("sender")
                .first()
            )

        message = Message.objects.create(
            conversation=conversation,
            sender_id=user_id,
            message_type=Message.MessageType.TEXT,
            content=content,
            reply_to=reply_to,
        )

        now = timezone.now()
        conversation.updated_at = now
        conversation.save(update_fields=["updated_at"])
        # Sending implies the sender has read everything so far.
        ConversationParticipant.objects.filter(
            conversation_id=conversation_id, user_id=user_id
        ).update(last_read_at=now)

        return serialize_message(message)

    @database_sync_to_async
    def mark_read(self, message_id, user_id):
        """
        Marks EVERY incoming message up to message_id as read (not just the newest),
        so ticks and unread counts stay correct after a reload.
        Returns False if the message isn't in this conversation.
        """
        if not Message.objects.filter(pk=message_id, conversation_id=self.conversation_id).exists():
            return False

        ids = list(
            Message.objects.filter(
                conversation_id=self.conversation_id, id__lte=message_id, is_deleted=False,
            )
            .exclude(sender_id=user_id)
            .exclude(message_type="system")
            .values_list("id", flat=True)
        )

        if ids:
            already = set(
                MessageRead.objects.filter(user_id=user_id, message_id__in=ids)
                .values_list("message_id", flat=True)
            )
            MessageRead.objects.bulk_create(
                [MessageRead(message_id=i, user_id=user_id) for i in ids if i not in already],
                ignore_conflicts=True,
            )

        ConversationParticipant.objects.filter(
            conversation_id=self.conversation_id, user_id=user_id
        ).update(last_read_at=timezone.now())
        return True



# ================================================================
# GIGS: live job feed
# ================================================================
#
# Every connected user joins:
#   gigs_remote              - remote jobs, visible to everyone
#   gigs_state_<their state> - jobs posted in their state
#   gigs_user_<id>           - personal events (e.g. "someone accepted your job")
# A job is broadcast to its state's group and, if remote, to gigs_remote.

GIG_GROUP_REMOTE = "gigs_remote"


def gig_state_group(state):
    return "gigs_state_" + state_slug(state)


def gig_user_group(user_id):
    return f"gigs_user_{user_id}"


def _display_name(user):
    return getattr(user, "display_name", None) or user.get_full_name() or user.username


def serialize_job(job):
    """The JSON a gig card needs. Sync-only (touches the ORM)."""
    employer = job.employer

    avatar = ""
    try:
        if employer.avatar:
            avatar = employer.avatar.url
    except Exception:
        avatar = ""

    description = (job.description or "").strip()
    return {
        "id": job.pk,
        "title": job.title,
        "description": description[:260],
        "budget": f"{job.budget:,.2f}",
        "budget_raw": str(job.budget),
        "symbol": job.currency.symbol,
        "currency": job.currency.code,
        "employer_id": employer.pk,
        "employer": _display_name(employer),
        "employer_username": employer.username,
        "initial": (employer.first_name or employer.username or "?")[:1].upper(),
        "avatar": avatar,
        "state": job.loc_state,
        "city": job.loc_city,
        "remote": bool(job.is_remote),
        "created": job.created_at.isoformat(),
        "url": reverse("hire_job_detail", args=[job.pk]),
    }


def _job_groups(job):
    groups = []
    if job.loc_state:
        groups.append(gig_state_group(job.loc_state))
    if job.is_remote or not groups:
        groups.append(GIG_GROUP_REMOTE)
    return groups


def broadcast_job_event(kind, job):
    """
    kind: "gig_new" | "gig_taken" | "gig_closed".
    Use through transaction.on_commit() so nobody sees a job that rolled back.
    """
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        payload = serialize_job(job) if kind == "gig_new" else {"id": job.pk}
        for group in _job_groups(job):
            async_to_sync(layer.group_send)(group, {"type": kind, "job": payload})
    except Exception:
        logger.exception("broadcast_job_event failed (%s, job %s)", kind, getattr(job, "pk", "?"))


def notify_user(user_id, kind, **data):
    """Personal live event, e.g. kind="gig_accepted"."""
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(gig_user_group(user_id), {"type": kind, **data})
    except Exception:
        logger.exception("notify_user failed (%s, user %s)", kind, user_id)


class GigsConsumer(AsyncWebsocketConsumer):
    """Read-only live feed. The page POSTs to HTTP views to post/accept jobs."""

    async def connect(self):
        self.joined_groups = []
        await self.accept()

        user = self.scope.get("user")
        if user is None or not user.is_authenticated:
            await self.close(code=4001)
            return

        try:
            state = await self.load_state(user.id)
        except Exception:
            logger.exception("Gigs: could not load user location")
            await self.close(code=3011)
            return

        groups = [GIG_GROUP_REMOTE, gig_user_group(user.id)]
        if state:
            groups.append(gig_state_group(state))

        for group in groups:
            await self.channel_layer.group_add(group, self.channel_name)
        self.joined_groups = groups

    async def disconnect(self, close_code):
        for group in getattr(self, "joined_groups", []):
            await self.channel_layer.group_discard(group, self.channel_name)
        self.joined_groups = []

    async def receive(self, text_data=None, bytes_data=None):
        # Clients only listen. A tiny "ping" keeps proxies from idling the socket out.
        if text_data == "ping":
            await self.send(text_data="pong")

    # one handler per group_send "type"
    async def gig_new(self, event):
        await self.send(text_data=json.dumps({"kind": "gig_new", "job": event["job"]}))

    async def gig_taken(self, event):
        await self.send(text_data=json.dumps({"kind": "gig_taken", "job": event["job"]}))

    async def gig_closed(self, event):
        await self.send(text_data=json.dumps({"kind": "gig_closed", "job": event["job"]}))

    async def gig_accepted(self, event):
        data = {k: v for k, v in event.items() if k != "type"}
        await self.send(text_data=json.dumps({"kind": "gig_accepted", **data}))

    @database_sync_to_async
    def load_state(self, user_id):
        User = get_user_model()
        row = User.objects.filter(pk=user_id).values("home_state").first()
        return (row or {}).get("home_state") or ""


# ================================================================
# INBOX: one socket per signed-in app, for the chat list
# ================================================================
#
# The app opens ONE socket here (ws/inbox/) while it is in the foreground. Every message in any of
# the user's conversations arrives on it, so the chat list, unread badges and ordering update live
# without polling or opening a socket per chat. Messages are still SENT over HTTP.

class InboxConsumer(AsyncWebsocketConsumer):

    async def connect(self):
        self.group = None
        self.user_id = None
        self._targets = {}      # conversation_id -> (expires_at, [other user ids]) for typing
        await self.accept()

        user = self.scope.get("user")
        if user is None or not user.is_authenticated:
            await self.close(code=4001)
            return

        self.user_id = user.id
        self.group = inbox_group(user.id)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.presence(True)

    async def disconnect(self, close_code):
        if self.group:
            await self.channel_layer.group_discard(self.group, self.channel_name)
            self.group = None
        if self.user_id:
            await self.presence(False)

    @database_sync_to_async
    def presence(self, online):
        """Online while the app's live connection is up; remember the moment it went away."""
        try:
            from . import presence_core
            if online:
                presence_core.mark_online(self.user_id)
            else:
                presence_core.mark_offline(self.user_id)
            presence_core.touch_last_seen(self.user_id)
            notify_presence(self.user_id, online)
        except Exception:
            logger.exception("presence update failed")

    @database_sync_to_async
    def heartbeat(self):
        try:
            from . import presence_core
            presence_core.mark_online(self.user_id)
        except Exception:
            logger.exception("presence heartbeat failed")

    async def receive(self, text_data=None, bytes_data=None):
        # A tiny "ping" keeps proxies from idling the socket out.
        if text_data == "ping":
            await self.send(text_data="pong")
            return
        if not self.group or not text_data or not text_data.startswith("{"):
            return
        try:
            data = json.loads(text_data)
        except (ValueError, TypeError):
            return
        if isinstance(data, dict) and data.get("type") == "presence":
            await self.heartbeat()
            return
        if isinstance(data, dict) and data.get("type") == "send":
            await self.handle_send(data)
            return
        if not isinstance(data, dict) or data.get("type") != "typing":
            return
        try:
            conversation_id = int(data.get("conversation_id"))
        except (TypeError, ValueError):
            return
        try:
            others = await self.typing_targets(conversation_id)
            typing = bool(data.get("typing"))
            for user_id in others:
                await self.channel_layer.group_send(
                    inbox_group(user_id),
                    {"type": "inbox_typing_event", "conversation_id": conversation_id,
                     "user_id": self.user_id, "typing": typing},
                )
        except Exception:
            logger.exception("Inbox typing failed")

    async def handle_send(self, data):
        """
        A text message sent over this connection. Answers on the same connection: {"kind": "ack", ...}
        with the saved message, or {"kind": "nack", ...} with a reason. The sender's phone treats a
        missing answer as "use the normal send instead"; sending the same client_id twice never makes
        two messages.
        """
        client_id = str(data.get("client_id") or "")[:64]
        try:
            conversation_id = int(data.get("conversation_id"))
        except (TypeError, ValueError):
            await self.send_nack(client_id, "invalid", "Nothing to send.")
            return
        # Flood guard: at most 30 sends in any 10 seconds on one connection.
        now = timezone.now().timestamp()
        recent = [t for t in getattr(self, "_sends", []) if now - t < 10]
        if len(recent) >= 30:
            self._sends = recent
            await self.send_nack(client_id, "rate", "You're sending too fast. Try again in a moment.")
            return
        recent.append(now)
        self._sends = recent
        try:
            result, error = await self.save_text(conversation_id, data.get("content"), data.get("reply_to"), client_id)
        except Exception:
            logger.exception("Live send failed")
            await self.send_nack(client_id, "server", "Could not send. Try again.")
            return
        if error:
            await self.send_nack(client_id, error[0], error[1])
            return
        await self.send(text_data=json.dumps({"kind": "ack", "client_id": client_id,
                                              "conversation_id": conversation_id, "message": result}))

    async def send_nack(self, client_id, code, text):
        await self.send(text_data=json.dumps({"kind": "nack", "client_id": client_id, "code": code, "text": text}))

    @database_sync_to_async
    def save_text(self, conversation_id, content, reply_to, client_id):
        from .api import send_text_live
        user = get_user_model().objects.get(pk=self.user_id)
        try:
            reply_id = int(reply_to) if reply_to else None
        except (TypeError, ValueError):
            reply_id = None
        return send_text_live(user, conversation_id, content, reply_id, client_id)

    async def typing_targets(self, conversation_id):
        """Who should see 'typing...' for this chat. Empty if the sender isn't in it or it is a big group."""
        now = timezone.now().timestamp()
        hit = self._targets.get(conversation_id)
        if hit and hit[0] > now:
            return hit[1]
        ids = await self.load_typing_targets(conversation_id)
        if len(self._targets) > 100:
            self._targets.clear()
        self._targets[conversation_id] = (now + 300, ids)
        return ids

    @database_sync_to_async
    def load_typing_targets(self, conversation_id):
        ids = list(ConversationParticipant.objects.filter(conversation_id=conversation_id)
                   .values_list("user_id", flat=True)[: LIVE_SMALL_CHAT_LIMIT + 1])
        if self.user_id not in ids or len(ids) > LIVE_SMALL_CHAT_LIMIT:
            return []
        return [i for i in ids if i != self.user_id]

    async def inbox_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "message",
            "conversation_id": event["conversation_id"],
            "message": event["message"],
        }))
        # The message is now on this person's open app: that is the grey double tick for the sender, so it
        # does not have to wait for the phone to ask. Small chats only, and never for your own messages.
        try:
            sender_id = (event.get("message") or {}).get("sender_id")
            if event.get("small") and self.user_id and sender_id and sender_id != self.user_id:
                await self.mark_delivered(event["conversation_id"])
        except Exception:
            logger.exception("mark_delivered failed")

    @database_sync_to_async
    def mark_delivered(self, conversation_id):
        n = ConversationParticipant.objects.filter(conversation_id=conversation_id, user_id=self.user_id) \
            .update(last_delivered_at=timezone.now())
        if n:
            notify_inbox_delivered(conversation_id, self.user_id)

    async def inbox_presence_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "presence",
            "username": event["username"],
            "online": event["online"],
            "last_seen": event["last_seen"],
        }))

    async def inbox_typing_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "typing",
            "conversation_id": event["conversation_id"],
            "user_id": event["user_id"],
            "typing": event["typing"],
        }))

    async def inbox_reaction_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "reaction",
            "conversation_id": event["conversation_id"],
            "message_id": event["message_id"],
            "reactions": event["reactions"],
        }))

    async def inbox_disappear_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "disappear",
            "conversation_id": event["conversation_id"],
            "seconds": event["seconds"],
            "by_user_id": event["by_user_id"],
        }))

    async def inbox_delivered_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "delivered",
            "conversation_id": event["conversation_id"],
            "receiver_id": event["receiver_id"],
        }))

    async def inbox_read_event(self, event):
        await self.send(text_data=json.dumps({
            "kind": "read",
            "conversation_id": event["conversation_id"],
            "reader_id": event["reader_id"],
            "message_id": event["message_id"],
        }))