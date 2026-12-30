"""Kontrola produkční konfigurace MCP a OAuth za proxy.

Platí jen pro zapnutý MCP server mimo DEBUG; vývoj a vypnutý server se
nemění. Chyby zastaví start aplikace (stejně jako chybné ``MCP_DOMAINS``):
server nesmí běžet s adresou OAuth, kterou klienti nemohou bezpečně použít,
ani s nastavením, které by se tiše neuplatnilo.
"""

from __future__ import annotations

import re

from django.core import checks
from django.core.exceptions import ImproperlyConfigured

MAX_TRUSTED_PROXY_HOPS = 5
# Origin, jak ho posílá prohlížeč: schéma https, hostitel malými písmeny
# (IDN v punycode), volitelný port, bez cesty a koncového lomítka.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
ORIGIN_RE = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*(?::(?P<port>[0-9]{{1,5}}))?")


def _is_origin(value: object) -> bool:
    """Přesný origin https://host[:port] (celý řetězec, port 1 až 65535)."""
    match = ORIGIN_RE.fullmatch(value) if isinstance(value, str) else None
    return bool(match) and (match["port"] is None or 0 < int(match["port"]) < 65536)


def _applies(s) -> bool:
    return bool(getattr(s, "MCP_ENABLED", False)) and not getattr(s, "DEBUG", False)


def production_errors(s) -> list[str]:
    """Chyby produkční konfigurace (prázdný seznam = v pořádku)."""
    errors: list[str] = []
    url = getattr(s, "API_PUBLIC_URL", "")
    # Stejná přísnost jako u Origin: malá písmena, bez mezer, řídicích znaků a cesty
    # (povoleno jen koncové lomítko); jinak by vznikl neplatný vydavatel OAuth.
    if not (isinstance(url, str) and _is_origin(url[:-1] if url.endswith("/") else url)):
        errors.append(
            "API_PUBLIC_URL musí být veřejná adresa https://host[:port] bez cesty, "
            "dotazu a přihlašovacích údajů (vydavatel OAuth a adresa MCP zdroje)."
        )
    origins = getattr(s, "MCP_ALLOWED_ORIGINS", [])
    if not isinstance(origins, list | tuple) or not all(_is_origin(o) for o in origins):
        errors.append(
            "MCP_ALLOWED_ORIGINS smí obsahovat jen přesné hodnoty https://host[:port] "
            "(malá písmena, bez cesty a koncového lomítka); jinak by se nikdy neshodovaly."
        )
    hops = getattr(s, "MCP_TRUSTED_PROXY_HOPS", 0)
    if type(hops) is not int or not 0 <= hops <= MAX_TRUSTED_PROXY_HOPS:
        errors.append(f"MCP_TRUSTED_PROXY_HOPS musí být celé číslo 0 až {MAX_TRUSTED_PROXY_HOPS}.")
    return errors


def verify(s) -> None:
    """Volá se při startu (AppConfig.ready)."""
    if not _applies(s):
        return
    errors = production_errors(s)
    if errors:
        raise ImproperlyConfigured("Neplatná produkční konfigurace MCP: " + " ".join(errors))


@checks.register(checks.Tags.security)
def proxy_hops_warning(app_configs=None, **kwargs):
    """Za proxy (SECURE_PROXY_SSL_HEADER) bez MCP_TRUSTED_PROXY_HOPS sdílejí všichni
    klienti limity podle adresy proxy (omezení DoS se uplatní na všechny najednou)."""
    from django.conf import settings

    if (
        _applies(settings)
        and getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
        and settings.MCP_TRUSTED_PROXY_HOPS == 0
    ):
        return [
            checks.Warning(
                "Aplikace běží za proxy, ale MCP_TRUSTED_PROXY_HOPS je 0: limity MCP a OAuth "
                "se počítají podle adresy proxy, ne klienta.",
                hint="Nastavte MCP_TRUSTED_PROXY_HOPS podle ověřeného počtu proxy, které "
                "doplňují X-Forwarded-For.",
                id="olaf_mcp.W001",
            )
        ]
    return []
