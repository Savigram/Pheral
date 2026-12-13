"""Public Privacy, Terms and account-deletion pages (Google Play needs real web addresses for these)."""
from django.conf import settings
from django.shortcuts import render

UPDATED = "13 December 2026"


def _ctx():
    return {
        "legal_name": getattr(settings, "LEGAL_NAME", "Pheral"),
        "support_email": getattr(settings, "SUPPORT_EMAIL", ""),
        "updated": UPDATED,
    }


def privacy(request):
    return render(request, "legal/privacy.html", _ctx())


def terms(request):
    return render(request, "legal/terms.html", _ctx())


def delete_account(request):
    return render(request, "legal/delete_account.html", _ctx())


def user_page(request, username):
    """The page behind a Pheral QR code or profile link. Opens the app on the right person."""
    from django.http import HttpResponse
    from django.utils.html import escape

    from .models import User

    u = User.objects.filter(username__iexact=username, is_active=True).first()
    if u:
        name = escape(u.username)
        title = f"Add @{name} on Pheral"
        line = f"<b>@{name}</b> is on Pheral. Tap the button to open the app and say hi."
        button = f'<a class="btn" href="intent://u/{name}#Intent;scheme=pheral;package=com.pheral.app;end">Open in Pheral</a>'
    else:
        title, line, button = "Link not valid", "This profile link isn't valid any more.", ""
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title><style>body{{font-family:Inter,system-ui,sans-serif;background:#fff;color:#141414;margin:0;"
        "display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}.c{max-width:340px;padding:24px}"
        "h1{font-size:22px;font-weight:600;margin:0 0 10px}p{color:#6E6E73;font-size:15px;line-height:1.5}"
        ".btn{display:inline-block;margin:18px 0 6px;background:#FF6B1A;color:#fff;padding:14px 26px;border-radius:26px;"
        "text-decoration:none;font-weight:500}.s{font-size:13px}</style></head><body><div class='c'>"
        f"<h1>{title}</h1><p>{line}</p>{button}<p class='s'>Don't have Pheral yet? Install it from your invite, then open this link again.</p>"
        "</div></body></html>"
    )
    return HttpResponse(html)
