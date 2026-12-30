"""Volání existujících zápisových endpointů OLAF Events z MCP nástrojů.

Obchodní logika zápisů (validace, kontrola oprávnění, audit aplikace,
notifikace účastníkům) je dnes přímo v DRF view funkcích. MCP ji proto
neduplikuje: sestaví interní požadavek jménem přihlášeného uživatele
a zavolá stejnou view funkci jako webová aplikace. MCP před tím ověřuje
vlastní oprávnění k objektu; view pak kontroluje oprávnění znovu.

Uživatel je ověřen OAuth tokenem MCP (Bearer), proto se CSRF, které
chrání jen přihlášení přes cookie, u interního požadavku neuplatňuje.

Odpověď view se modelu nikdy nepředává: obsahuje data, která MCP
nevydává. Nástroj z ní použije jen stavový kód a chybové zprávy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rest_framework.test import APIRequestFactory, force_authenticate

from .events_tools import safe_text
from .tools import ToolContext

_factory = APIRequestFactory()
INTERNAL_PATH = "/api/internal/mcp/"
MAX_ERROR_TEXT = 300


@dataclass(frozen=True)
class ViewResult:
    status: int
    data: Any

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


def call(ctx: ToolContext, view, method: str, data: dict | None = None, **kwargs) -> ViewResult:
    extra = {"HTTP_HOST": ctx.http_host} if ctx.http_host else {}
    request = getattr(_factory, method)(INTERNAL_PATH, data or {}, format="json", **extra)
    force_authenticate(request, user=ctx.user)
    response = view(request, **kwargs)
    return ViewResult(response.status_code, getattr(response, "data", None))


def error_text(result: ViewResult) -> str:
    """Validační chyby aplikace jako krátký text (týkají se vstupu uživatele)."""
    data = result.data
    parts: list[str] = []

    def walk(value, prefix=""):
        if isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, f"{key}" if not prefix else f"{prefix}.{key}")
        elif isinstance(value, list | tuple):
            for inner in value:
                walk(inner, prefix)
        elif value is not None:
            parts.append(f"{prefix}: {value}" if prefix and prefix != "detail" else str(value))

    walk(data)
    text = "; ".join(parts) or "Aplikace změnu odmítla."
    return safe_text(text[:MAX_ERROR_TEXT])
