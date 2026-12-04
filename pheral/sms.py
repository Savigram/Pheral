import logging

import requests
from django.conf import settings

logger = logging.getLogger("pheral")


def _send_twilio(phone_e164, text):
    sid = getattr(settings, "TWILIO_ACCOUNT_SID", "")
    token = getattr(settings, "TWILIO_AUTH_TOKEN", "")
    if not (sid and token):
        return False
    data = {"To": phone_e164, "Body": text}
    service = getattr(settings, "TWILIO_MESSAGING_SERVICE_SID", "")
    if service:
        data["MessagingServiceSid"] = service
    else:
        data["From"] = getattr(settings, "TWILIO_FROM_NUMBER", "")
    try:
        r = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                          data=data, auth=(sid, token), timeout=10)
        ok = r.status_code in (200, 201)
        if not ok:
            logger.error("Twilio rejected SMS (%s): %s", r.status_code, r.text[:300])
        return ok
    except requests.RequestException:
        logger.exception("Twilio request failed")
        return False


def send_sms(phone_e164, text):
    """True if a provider accepted the message. Never raises, so a provider outage can't crash signup.

    SMS_PROVIDER=twilio  -> Twilio for everyone.
    SMS_PROVIDER=termii  -> Termii for everyone.
    SMS_PROVIDER=auto    -> Nigerian (+234) numbers via Termii when it is set up, everyone else via Twilio.
    """
    mode = getattr(settings, "SMS_PROVIDER", "auto")
    if mode == "twilio":
        return _send_twilio(phone_e164, text)
    if mode == "auto" and not (phone_e164.startswith("+234") and getattr(settings, "TERMII_API_KEY", "")):
        return _send_twilio(phone_e164, text)
    return _send_termii(phone_e164, text)


def _send_termii(phone_e164, text):
    key = getattr(settings, "TERMII_API_KEY", "")
    if not key:
        return False
    try:
        r = requests.post(
            f"{getattr(settings, 'TERMII_BASE_URL', 'https://api.ng.termii.com')}/api/sms/send",
            json={
                "api_key": key,
                "to": phone_e164.lstrip("+"),            # Termii wants 2348012345678, no plus
                "from": settings.TERMII_SENDER_ID,
                "sms": text,
                "type": "plain",
                "channel": getattr(settings, "TERMII_CHANNEL", "dnd"),
            },
            timeout=10,
        )
        ok = r.status_code == 200
        if not ok:
            logger.error("Termii rejected SMS (%s): %s", r.status_code, r.text[:300])
        return ok
    except requests.RequestException:
        logger.exception("Termii request failed")
        return False


def send_otp_sms(phone_e164, code, purpose):
    what = "password reset" if purpose == "password_reset" else "verification"
    return send_sms(phone_e164, f"Your Pheral {what} code is {code}. It expires in 10 minutes. Never share it.")