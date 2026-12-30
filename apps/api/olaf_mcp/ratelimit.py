"""Sdílený limit volání přes databázi (bez Redisu).

Pevné okno: jeden řádek na (klíč, začátek okna). Zvýšení je jeden atomický
příkaz ``INSERT ... ON CONFLICT DO UPDATE``, takže limit platí napříč
procesy i instancemi. Klíče s IP adresou se ukládají jen jako HMAC otisk.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import connection
from django.utils.crypto import salted_hmac
from django.utils.timezone import now as _now

from .models import McpRateCounter


@dataclass(frozen=True)
class RateResult:
    allowed: bool
    retry_after: int
    count: int = 0


def _window_start(now: datetime, window_seconds: int) -> datetime:
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - epoch % window_seconds, tz=UTC)


def hit(key: str, limit: int, window_seconds: int) -> RateResult:
    """Započítá jedno volání a vrátí, zda se ještě vešlo do limitu."""
    now = _now()
    start = _window_start(now, window_seconds)
    table = connection.ops.quote_name(McpRateCounter._meta.db_table)
    key_col = connection.ops.quote_name("key")
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} ({key_col}, window_start, count) VALUES (%s, %s, 1) "
            f"ON CONFLICT ({key_col}, window_start) DO UPDATE SET count = {table}.count + 1 "
            "RETURNING count",  # tabulka z _meta, hodnoty jako parametry
            [key[:128], start],
        )
        count = cursor.fetchone()[0]
    retry_after = max(1, int((start + timedelta(seconds=window_seconds) - now).total_seconds()))
    return RateResult(allowed=count <= limit, retry_after=retry_after, count=count)


def peek(key: str, limit: int, window_seconds: int) -> RateResult:
    """Zjistí stav bez započítání (pro kontrolu před drahou operací)."""
    now = _now()
    start = _window_start(now, window_seconds)
    count = (
        McpRateCounter.objects.filter(key=key[:128], window_start=start)
        .values_list("count", flat=True)
        .first()
        or 0
    )
    retry_after = max(1, int((start + timedelta(seconds=window_seconds) - now).total_seconds()))
    return RateResult(allowed=count < limit, retry_after=retry_after, count=count)


def _parse_ip(value: str):
    """IP adresa i ve tvaru ``ip:port`` nebo ``[v6]:port``; jinak None."""
    value = value.strip()
    if value.startswith("[") and "]" in value:
        value = value[1 : value.index("]")]
    elif value.count(":") == 1:
        value = value.split(":", 1)[0]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address


def client_ip(request) -> str:
    """Klíč klienta pro limity: IPv4 adresa, u IPv6 celá síť /64.

    Za proxy se bere X-Forwarded-For jen z důvěryhodného počtu skoků
    (``MCP_TRUSTED_PROXY_HOPS``, výchozí 0 = REMOTE_ADDR). Hodnotu pro
    produkci je nutné nastavit podle skutečné proxy a ověřit tvar hlavičky.
    """
    hops = settings.MCP_TRUSTED_PROXY_HOPS
    address = None
    if hops > 0:
        forwarded = [
            part.strip()
            for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
            if part.strip()
        ]
        if len(forwarded) >= hops:
            address = _parse_ip(forwarded[-hops])
    if address is None:
        address = _parse_ip(request.META.get("REMOTE_ADDR", ""))
    if address is None:
        return "unknown"
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def ip_key(prefix: str, request) -> str:
    digest = salted_hmac("olaf_mcp.ratelimit", client_ip(request)).hexdigest()[:32]
    return f"{prefix}:ip:{digest}"
