"""Vypínač MCP: dokud je MCP_ENABLED=False, MCP a OAuth adresy neexistují.

Middleware stojí na začátku řetězce, takže vypnutý stav vrací 404 dřív,
než se dostane ke slovu jakýkoli jiný kód (session, CSRF, OAuth knihovna).
"""
from __future__ import annotations

from django.conf import settings
from django.http import HttpResponseNotFound

GATED_PREFIXES = ("/mcp/", "/oauth/", "/.well-known/oauth-")


def is_gated_path(path: str) -> bool:
    return path == "/mcp" or path.startswith(GATED_PREFIXES)


class McpGateMiddleware:
    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        if is_gated_path(request.path_info) and not settings.MCP_ENABLED:
            return HttpResponseNotFound()
        return self.get_response(request)
