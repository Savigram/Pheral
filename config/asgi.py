"""
ASGI entry point.

NOTE: this replaces your config/asgi.py. I have not seen your current one, so compare the two before
copying this over. What it does:

  * browsers keep the existing path: Origin check + Django session login
  * the mobile app connects with ?ticket=<from POST /api/v1/ws-ticket/>: no Origin header exists
    for a native app, and the ticket is single use and expires in 30 seconds
"""
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# Must run before anything imports models.
django_asgi_app = get_asgi_application()

from channels.auth import AuthMiddlewareStack  # noqa: E402
from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from pheral.api import TicketAuthMiddleware, WebsocketDispatch  # noqa: E402
from pheral.routing import websocket_urlpatterns  # noqa: E402

router = URLRouter(websocket_urlpatterns)

browser_app = AllowedHostsOriginValidator(AuthMiddlewareStack(router))
ticket_app = TicketAuthMiddleware(router)

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": WebsocketDispatch(ticket_app, browser_app),
})