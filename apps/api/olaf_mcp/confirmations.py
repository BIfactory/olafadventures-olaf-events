"""Potvrzení citlivých a hromadných zápisů přes MCP člověkem.

1. Volání nástroje bez ``confirmation`` nic nezmění. Vrátí náhled změny,
   potvrzovací kód a odkaz na stránku se schválením v OLAF.
2. Uživatel otevře odkaz, přihlášený do OLAF, a změnu tam schválí
   (session aplikace + CSRF; tokeny MCP ani API tokeny tam neplatí).
3. Druhé volání nástroje se stejnými argumenty a kódem změnu provede.

Samotný kód tedy k provedení nestačí: AI klient ho zná, ale schválit
ho může jen přihlášený uživatel v rozhraní OLAF. Potvrzení je:

* časově omezené (``CONFIRMATION_TTL``),
* jednorázové (spotřebuje se pod zámkem v transakci zápisu),
* vázané na uživatele, klienta (client_id), nástroj, přesné argumenty
  a otisk stavu objektu z náhledu; změna stavu ho zneplatní.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .models import McpConfirmation
from .tools import ToolContext, ToolError

CONFIRMATION_TTL = timedelta(minutes=10)
CONFIRMATION_FIELD = "confirmation"
CONFIRMATION_SCHEMA = {
    "type": "string",
    "minLength": 20,
    "maxLength": 100,
    "pattern": "^[A-Za-z0-9_-]+$",
    "description": (
        "Potvrzovací kód z náhledu. Použijte ho až poté, co uživatel změnu "
        "schválil v OLAF na adrese approval_url."
    ),
}
INVALID_MESSAGE = (
    "Potvrzení je neplatné, prošlé, už použité nebo patří k jiné operaci. "
    "Vyžádejte si nový náhled."
)
PENDING_MESSAGE = (
    "Změna zatím nebyla schválena. Uživatel ji musí potvrdit v OLAF na adrese "
    "approval_url z náhledu; pak nástroj zavolejte znovu."
)
STALE_MESSAGE = (
    "Akce se od náhledu změnila. Potvrzení bylo zneplatněno; vyžádejte si nový náhled."
)


class StaleConfirmation(Exception):
    """Stav objektu se od náhledu změnil."""


def _digest(value) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_token(raw) -> str:
    return hashlib.sha256(str(raw).encode()).hexdigest()


def operation_arguments(arguments: dict) -> dict:
    return {k: v for k, v in arguments.items() if k != CONFIRMATION_FIELD}


def approval_url(confirmation: McpConfirmation) -> str:
    path = reverse("olaf_mcp:confirmation", args=[confirmation.public_id])
    return f"{settings.API_PUBLIC_URL.rstrip('/')}{path}"


def issue(ctx: ToolContext, arguments: dict, state, *, title: str, preview: dict) -> dict:
    """Vydá potvrzení čekající na schválení uživatelem."""
    raw = secrets.token_urlsafe(32)
    confirmation = McpConfirmation.objects.create(
        token_hash=_hash_token(raw),
        public_id=secrets.token_urlsafe(16),
        user=ctx.user,
        client_id=ctx.client_id,
        client_name=ctx.client_name[:255],
        tool=ctx.tool_name,
        title=title,
        arguments_hash=_digest(operation_arguments(arguments)),
        state_hash=_digest(state),
        preview=preview,
        expires_at=timezone.now() + CONFIRMATION_TTL,
    )
    ctx.notes["audit_detail"] = "preview"
    return {
        "confirmation": raw,
        "approval_url": approval_url(confirmation),
        "confirmation_expires_at": confirmation.expires_at.isoformat(),
    }


def _matching(ctx: ToolContext, arguments: dict):
    return McpConfirmation.objects.filter(
        token_hash=_hash_token(arguments.get(CONFIRMATION_FIELD)),
        user=ctx.user,
        client_id=ctx.client_id,
        tool=ctx.tool_name,
        arguments_hash=_digest(operation_arguments(arguments)),
    )


def consume(ctx: ToolContext, arguments: dict, state) -> None:
    """Spotřebuje schválené potvrzení. Volat uvnitř transakce zápisu, pod zámkem objektu.

    Neplatné nebo neschválené potvrzení vyhodí ToolError (nic se nespotřebuje),
    změněný stav vyhodí StaleConfirmation (volající potvrzení zneplatní).
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("consume() musí běžet v transakci zápisu")
    now = timezone.now()
    confirmation = (
        _matching(ctx, arguments)
        .select_for_update()
        .filter(used_at__isnull=True, expires_at__gt=now)
        .first()
    )
    if confirmation is None:
        ctx.notes["audit_detail"] = "confirmation_invalid"
        raise ToolError(INVALID_MESSAGE, code="confirmation_invalid")
    if confirmation.approved_at is None:
        ctx.notes["audit_detail"] = "confirmation_pending"
        raise ToolError(PENDING_MESSAGE, code="confirmation_pending")
    if confirmation.state_hash != _digest(state):
        raise StaleConfirmation
    confirmation.used_at = now
    confirmation.save(update_fields=["used_at"])
    ctx.notes["audit_detail"] = "confirmed"


def invalidate(ctx: ToolContext, arguments: dict) -> None:
    _matching(ctx, arguments).filter(used_at__isnull=True).update(used_at=timezone.now())


def _decidable(user, public_id: str):
    return McpConfirmation.objects.filter(
        public_id=public_id,
        user=user,
        used_at__isnull=True,
        approved_at__isnull=True,
        expires_at__gt=timezone.now(),
    )


def pending_for(user, public_id: str) -> McpConfirmation | None:
    """Potvrzení, které smí daný uživatel na stránce OLAF schválit nebo odmítnout."""
    return _decidable(user, public_id).first()


def decide(user, public_id: str, *, approve: bool) -> bool:
    """Schválí nebo odmítne potvrzení; vrací False, pokud už nebylo k dispozici."""
    now = timezone.now()
    changes = {"approved_at": now} if approve else {"used_at": now}
    return _decidable(user, public_id).update(**changes) == 1
