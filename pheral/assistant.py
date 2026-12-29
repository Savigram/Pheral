"""
Pheral Assistant (v0): an ask-only helper. POST /api/v1/assistant/ {"message": "...", "history": [{"role": "user"|"assistant", "text": "..."}]}.

Deliberately small and safe:
  - It can only answer in text. It cannot move money, send messages, or read anyone's data.
  - Only the person's typed question and the last few turns they sent are forwarded. No name, phone, balance, contacts or chats.
  - It is OFF until GEMINI_API_KEY is set on the server (returns 503 "assistant_off").
  - Per-user and global daily caps keep it inside the free tier. On the free tier the provider may use prompts to
    improve its products, so the app warns people not to type private details.
Env vars (Render only, never in git): GEMINI_API_KEY, optional GEMINI_MODEL, ASSISTANT_DAILY_LIMIT, ASSISTANT_GLOBAL_DAILY.
Pheral is a messaging app, not a bank. Payments in Pocket are processed by Flutterwave.
"""
import logging
import os

import requests
from django.core.cache import cache
from django.urls import path
from django.utils import timezone
from rest_framework.response import Response

from .api import Base, err

log = logging.getLogger(__name__)

MAX_QUESTION = 500
MAX_TURNS = 6
MAX_TURN_CHARS = 600

SYSTEM_PROMPT = """You are the Pheral Assistant, a small helper inside Pheral, a Nigeria-first private messaging app with a money feature called Pocket.
Rules you must always follow:
- Answer in short, plain English (or simple Pidgin if the person writes in Pidgin). Keep answers under 120 words.
- You can only give information. You cannot send money, send messages, change settings or look up anyone's account. If asked to, say you cannot do that yet and explain where in the app they can do it themselves.
- Pheral is a messaging app, not a bank. Payments in Pocket are processed by Flutterwave. Never say Flutterwave holds anyone's funds.
- Never say Pheral is encrypted, end-to-end encrypted, secure from hackers or unhackable. Never promise that anything is private.
- Money actions in the app need the person's 6-digit Pocket PIN. Never ask the person for their PIN, password, OTP, card number or account details, and tell them never to share these with anyone, including Pheral staff.
- If you are not sure how the app works, say you are not sure and suggest they message Elsa in Pheral Care (the support chat). Do not invent features, fees, limits or dates.
- For legal, tax or investment questions, give general information only and say they should ask a professional.
- Refuse requests for scams, fraud, harassment or anything illegal."""


def _key():
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _model():
    return os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"


def _limit(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def _count(key):
    """Add one to a day counter and return the new value (works with the local and the Redis cache)."""
    today = timezone.now().strftime("%Y%m%d")
    k = f"assistant:{key}:{today}"
    cache.add(k, 0, 60 * 60 * 26)
    try:
        return cache.incr(k)
    except ValueError:
        cache.set(k, 1, 60 * 60 * 26)
        return 1


def _clean_history(raw):
    out = []
    if not isinstance(raw, list):
        return out
    for turn in raw[-MAX_TURNS:]:
        if not isinstance(turn, dict):
            continue
        role = "model" if turn.get("role") == "assistant" else "user"
        text = str(turn.get("text") or "").strip()[:MAX_TURN_CHARS]
        if text:
            out.append({"role": role, "parts": [{"text": text}]})
    # Gemini wants the conversation to start with a user turn.
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


class AssistantView(Base):
    def post(self, request):
        key = _key()
        if not key:
            return err("assistant_off", "The assistant isn't available yet.", 503)
        text = str(request.data.get("message") or "").strip()
        if not text:
            return err("invalid", "Type a question.")
        if len(text) > MAX_QUESTION:
            return err("invalid", f"Keep your question under {MAX_QUESTION} characters.")

        per_user = _limit("ASSISTANT_DAILY_LIMIT", 20)
        if _count(f"u{request.user.pk}") > per_user:
            return err("limit", "You've reached today's limit for the assistant. Try again tomorrow.", 429)
        if _count("all") > _limit("ASSISTANT_GLOBAL_DAILY", 800):
            return err("busy", "The assistant is busy right now. Please try again later.", 429)

        contents = _clean_history(request.data.get("history")) + [{"role": "user", "parts": [{"text": text}]}]
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": 400, "temperature": 0.3},
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{_model()}:generateContent"
        try:
            r = requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=20)
        except requests.RequestException:
            log.warning("assistant: provider unreachable")
            return err("unavailable", "The assistant couldn't answer. Please try again.", 502)
        if r.status_code != 200:
            # Never log the key or the question; the status code is enough to debug.
            log.warning("assistant: provider returned %s", r.status_code)
            return err("unavailable", "The assistant couldn't answer. Please try again.", 502)
        try:
            cand = r.json()["candidates"][0]
            reply = "".join(p.get("text", "") for p in cand["content"]["parts"]).strip()
        except (KeyError, IndexError, TypeError, ValueError):
            reply = ""
        if not reply:
            return err("unavailable", "The assistant couldn't answer that. Try asking it another way.", 502)
        return Response({"reply": reply})


urlpatterns = [
    path("assistant/", AssistantView.as_view()),
]
