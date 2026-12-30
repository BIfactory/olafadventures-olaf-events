from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def health(_request):
    return JsonResponse({"status": "ok", "service": "olaf-api"})


urlpatterns = [
    path("admin/", admin.site.urls),
    # Container Apps probes /healthz; keep /health/ around for back-compat.
    path("health/", health),
    path("healthz", health),
    path("api/auth/", include("accounts.urls", namespace="accounts")),
    path("api/workspaces/", include("workspaces.urls", namespace="workspaces")),
    path("api/events/", include("events.urls", namespace="events")),
    # Veřejné API pro externí konzumenty (olafadventures.cz, atd.).
    # Bez auth, CORS *, cache 60 s. Spec: repo hulinl/olafadventures-web
    # docs/olaf-events-public-api-spec.md.
    path("api/public/", include("events.public_api_urls")),
    path("api/communities/", include("communities.urls", namespace="communities")),
    path("api/discussions/", include("discussions.urls", namespace="discussions")),
    path("api/gear/", include("gear.urls", namespace="gear")),
    path(
        "api/notifications/",
        include("notifications.urls", namespace="notifications"),
    ),
    path("api/audit/", include("audit.urls", namespace="audit")),
    path("api/contracts/", include("contracts.urls", namespace="contracts")),
    path("api/races/", include("races.urls", namespace="races")),
    path(
        "api/personal-calendar/",
        include("personal_calendar.urls", namespace="personal_calendar"),
    ),
    # MCP server + OAuth (/mcp, /oauth/*, /.well-known/oauth-*), za vypínačem
    # MCP_ENABLED (olaf_mcp.gate).
    path("", include("olaf_mcp.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(
        settings.PRIVATE_MEDIA_URL, document_root=settings.PRIVATE_MEDIA_ROOT
    )
