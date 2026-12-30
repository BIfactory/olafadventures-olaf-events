"""Adresy MCP a OAuth. Vystavuje se jen to, co MCP potřebuje.

Ze sady django-oauth-toolkit se záměrně nevystavuje: správa aplikací a
tokenů přes web, device flow, introspekce, OIDC a správa registrace
(RFC 7592). Celý soubor je za vypínačem ``olaf_mcp.gate``.
"""
from django.urls import include, path
from oauth2_provider import views as oauth_views

from . import approvals, connections, oauth, server

oauth_patterns = (
    [
        path("authorize/", oauth.McpAuthorizationView.as_view(), name="authorize"),
        path("token/", oauth.McpTokenView.as_view(), name="token"),
        path("revoke_token/", oauth.McpRevokeTokenView.as_view(), name="revoke-token"),
        path("register/", oauth.McpClientRegistrationView.as_view(), name="dcr-register"),
        path(
            "register/<str:client_id>/",
            oauth.registration_management_disabled,
            name="dcr-register-management",
        ),
    ],
    "oauth2_provider",
)

metadata_patterns = [
    path(
        ".well-known/oauth-authorization-server",
        oauth_views.OAuthServerMetadataView.as_view(),
        name="oauth-server-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource",
        oauth_views.OAuthProtectedResourceMetadataView.as_view(),
        name="oauth-protected-resource-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource/mcp",
        oauth_views.OAuthProtectedResourceMetadataView.as_view(),
        name="oauth-protected-resource-metadata-mcp",
    ),
]

connection_patterns = (
    [
        path("connections/", connections.connections, name="connections"),
        path("connections/<int:application_id>/revoke/", connections.revoke, name="revoke"),
        path("confirmations/<str:public_id>/", approvals.confirmation_page, name="confirmation"),
    ],
    "olaf_mcp",
)

urlpatterns = [
    path("oauth/", include(oauth_patterns)),
    path("oauth/", include(connection_patterns)),
    *metadata_patterns,
    path("mcp", server.mcp_endpoint, name="mcp"),
]
