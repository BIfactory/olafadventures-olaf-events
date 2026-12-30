"""Zápis auditních událostí MCP. Selhání auditu nikdy neshodí požadavek."""
from __future__ import annotations

import logging

from .models import McpAuditEvent

logger = logging.getLogger("olaf_mcp")

Kind = McpAuditEvent.Kind
Outcome = McpAuditEvent.Outcome


def record(
    kind: str,
    *,
    outcome: str = Outcome.OK,
    user=None,
    application=None,
    client_id: str = "",
    tool: str = "",
    scopes: str | list | frozenset = "",
    detail: str = "",
) -> None:
    if application is not None:
        client_id = application.client_id
        client_name = application.name or ""
    else:
        client_name = ""
    if not isinstance(scopes, str):
        scopes = " ".join(sorted(scopes))
    user_id = getattr(user, "pk", None) if user is not None and user.is_authenticated else None
    try:
        McpAuditEvent.objects.create(
            kind=kind,
            outcome=outcome,
            user_id=user_id,
            client_id=(client_id or "")[:100],
            client_name=client_name[:100],
            tool=tool[:64],
            scopes=scopes[:200],
            detail=detail[:64],
        )
    except Exception:  # audit nesmí rozbít hlavní tok
        logger.exception("MCP audit write failed (kind=%s)", kind)
