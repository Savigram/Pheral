from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path

from pheral import api_more, features, legal, views


def healthz(request):
    """Uptime / load-balancer check. No database, no login."""
    return HttpResponse("ok", content_type="text/plain")


urlpatterns = [
    path("healthz/", healthz),
    path("privacy/", legal.privacy),
    path("terms/", legal.terms),
    path("delete-account/", legal.delete_account),
    path("join/<str:code>/", api_more.join_page),
    path("u/<str:username>/", legal.user_page),
    path("admin/", admin.site.urls),
    path("", include("pheral.urls")),

    # Mobile app API. api.py = auth, chats, wallet basics, gigs, feed. api_more.py = groups,
    # group payments, bills, cards, FX, bank accounts, contacts sync, presence.
    path("api/v1/", include("pheral.api")),
    path("api/v1/", include("pheral.api_more")),
    path("api/v1/", include("pheral.pin")),
    path("api/v1/", include("pheral.features")),
    path("api/v1/", include("pheral.ads")),
    path("api/v1/", include("pheral.class_features")),
    path("api/v1/", include("pheral.agent_chat")),
    path("api/v1/", include("pheral.agent_group")),

    path("manifest.json", views.pwa_manifest, name="pwa_manifest"),
    path("service-worker.js", views.service_worker, name="service_worker"),
]


# ============================================================
# MEDIA FILES: DEVELOPMENT ONLY (production uses Cloudinary)
# ============================================================

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
