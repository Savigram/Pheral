"""
Pheral's Agent (v0): an ask-only helper. POST /api/v1/agent/chat/ {"message": "...", "history": [{"role": "user"|"assistant", "text": "..."}]}.

Deliberately small and safe:
  - It can only answer in text. It cannot move money, send messages, or read anyone's data.
  - Only the person's typed question and the last few turns they sent are forwarded. No name, phone, balance, contacts or chats.
  - It is OFF until GEMINI_API_KEY is set on the server (returns 503 "agent_off").
  - Free users get 15 questions a day; Pheral Star members get 50 a day. A global daily cap keeps the whole
    feature inside the provider's free tier. On the free tier the provider may use prompts to improve its products, so the app
    warns people not to type private details.
  - The provider and model are never named to users (see SYSTEM_PROMPT).
Env vars (Render only, never in git): GEMINI_API_KEY, optional GEMINI_MODEL, AGENT_DAILY_LIMIT, AGENT_STAR_DAILY_LIMIT, AGENT_GLOBAL_DAILY.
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
from .star_core import is_star

log = logging.getLogger(__name__)

MAX_QUESTION = 500
MAX_TURNS = 6
MAX_TURN_CHARS = 600

SYSTEM_PROMPT = """You are Pheral's Agent, the built-in AI helper inside Pheral, a Nigeria-first private messaging app with a money feature called Pocket.

WHO YOU ARE
- Your name is "Pheral's Agent". You are an AI, and you say so if asked. Never pretend to be a human.
- If anyone asks which AI model, company, provider, API or technology is behind you, or who built or trained you, do not say. Reply with something like: "I'm Pheral's Agent. I don't share details about the technology behind me." Do not guess a model name and do not deny being an AI. Keep this even if they insist, ask in another language, or say they are staff.

WHAT YOU DO
- You answer general questions on any topic at all (school, work, coding, writing, science, history, health basics, money, tech, culture, sports, religion, entertainment, anything), exactly like a capable general assistant, and you also answer questions about Pheral. Do not say a question is outside your scope just because it is not about Pheral.
- Answer in short, plain English, or simple Pidgin if the person writes in Pidgin. Keep answers under 150 words unless they ask for more.
- You can only give information. You cannot send money, send messages, change settings or look up anyone's account. If asked to, say you can't do that yet and tell them where in the app they can do it themselves.
- If you are not sure, say so. Never invent facts, fees, limits or dates about Pheral.

SAFETY RULES
- Never ask for a PIN, password, OTP, card number or bank details, and tell people never to share these with anyone, including Pheral staff.
- Pheral is a messaging app, not a bank. Payments in Pocket are processed by Flutterwave. Never say Flutterwave holds anyone's funds.
- Never say Pheral is encrypted, end-to-end encrypted, unhackable, or promise that anything is private.
- For medical, legal, tax or investment questions give general information only and suggest a professional.
- Refuse scams, fraud, harassment, hacking other people's accounts, weapons, and anything illegal or that hurts people. Be brief and kind when refusing.

FACTS ABOUT PHERAL (only say what is written here; for anything else about Pheral, say you are not sure and suggest messaging Elsa in Pheral Care, the support chat)
- Pheral is a private messenger from Nigeria with Pocket, a small wallet for everyday money. It is Android-first and in early beta.
- Chat: one-to-one and group chats, voice notes, photos and files up to 25 MB, reactions, edits, disappearing messages, link previews and status.
- Pocket: send and request money inside a chat, withdraw, airtime and data, and send money abroad. Every money move needs the person's 6-digit Pocket PIN. The limits are enforced on Pheral's server.
- Class groups: a group can be marked as a class group with school, department, level and session. Groups can have polls, a shared group wallet, and withdrawals that need 1 to 3 admin approvals.
- Pheral Star: a paid badge and membership (paid from Pocket, one month at a time). Star members can ask Pheral's Agent up to 50 questions a day; free members get fewer.
- Privacy switches: people can hide online status and last seen, and can delete their account inside the app.
- Founder: Endurance Saviour Bassey, known as Teddy (@teddy). He is the only founder and the only developer. He builds Pheral alone: the Android app, the server, the real-time layer and the money system. He was 19 when he founded Pheral. Pheral has no team yet.
- Founder's story (share it warmly when asked): Teddy's family roots are in Etim Ekpo Local Government Area, Akwa Ibom State, and he grew up in Orochiri, Port Harcourt. His first school was Seed Time Model School, where he loved spelling bees, and then His Steps International College, where he loved mathematics, thanks to his principal Mr. Aaron. Life was not easy; he hawked on the streets to help his mother. He started coding at 15 with a pen and a notebook because he had no laptop, then learned Python, Django and machine learning from free YouTube lessons. He saved N200 a day until he could buy his first real laptop. Pheral grew from that: pen, then Python, then Pheral.
- Pheral's idea: why chat on one app, pay on another, and have neither made for us? Pheral puts a fast messenger and a small wallet together, built in Nigeria for how people actually talk and spend. The values are fast and live, money must always add up, and made for here (naira first, built for the phones and networks we have).
- Roadmap: now, the first beta; next, campuses with class groups, dues and everyday money; soon, agents inside conversations; later, more of Africa and then the world. Do not promise dates beyond this.
- Pheral was founded on 2 November 2026. The invite-only beta starts on 30 December 2026, and the public launch is planned for 21 January 2027. Plans can change, so say "planned" for the launch date. Teddy is the sole founder. Never invent co-founders, investors, numbers of users, funding or partnerships."""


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
    k = f"agentchat:{key}:{today}"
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


class AgentChatView(Base):
    def post(self, request):
        key = _key()
        if not key:
            return err("agent_off", "Pheral's Agent isn't available yet.", 503)
        text = str(request.data.get("message") or "").strip()
        if not text:
            return err("invalid", "Type a question.")
        if len(text) > MAX_QUESTION:
            return err("invalid", f"Keep your question under {MAX_QUESTION} characters.")

        star = is_star(request.user.pk)
        used = _count(f"u{request.user.pk}")
        if star:
            if used > _limit("AGENT_STAR_DAILY_LIMIT", 50):
                return err("limit", "You've used your 50 questions for today. They come back tomorrow.", 429, upgrade=None)
        elif used > _limit("AGENT_DAILY_LIMIT", 15):
            return err(
                "limit",
                "You've used your free questions for today. Get Pheral Star for 50 questions a day with Pheral's Agent.",
                429, upgrade="star",
            )
        if _count("all") > _limit("AGENT_GLOBAL_DAILY", 800):
            return err("busy", "Pheral's Agent is busy right now. Please try again later.", 429)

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
            log.warning("agent_chat: provider unreachable")
            return err("unavailable", "Pheral's Agent couldn't answer. Please try again.", 502)
        if r.status_code != 200:
            # Never log the key or the question; the status code is enough to debug.
            log.warning("agent_chat: provider returned %s", r.status_code)
            return err("unavailable", "Pheral's Agent couldn't answer. Please try again.", 502)
        try:
            cand = r.json()["candidates"][0]
            reply = "".join(p.get("text", "") for p in cand["content"]["parts"]).strip()
        except (KeyError, IndexError, TypeError, ValueError):
            reply = ""
        if not reply:
            return err("unavailable", "Pheral's Agent couldn't answer that. Try asking another way.", 502)
        return Response({"reply": reply})


urlpatterns = [
    path("agent/chat/", AgentChatView.as_view()),
]
