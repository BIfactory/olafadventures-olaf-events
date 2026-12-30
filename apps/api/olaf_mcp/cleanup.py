"""Bezpečný úklid MCP/OAuth dat.

Maže jen:
* prošlé tokeny a granty (funkce knihovny ``clear_expired``, respektuje
  ochranu proti opakovanému použití refresh tokenů),
* dynamicky registrované klienty (``McpClient``) bez jakéhokoli tokenu a
  grantu, kteří se dlouho nepoužili; aplikace založené jinak se nemažou,
* stará počítadla limitů a auditní záznamy po uplynutí doby uchování.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from oauth2_provider.models import AccessToken, Grant, RefreshToken, clear_expired

from . import audit
from .models import McpAuditEvent, McpClient, McpConfirmation, McpRateCounter


@dataclass
class CleanupReport:
    expired_tokens: str = "skipped"
    clients: int = 0
    rate_counters: int = 0
    audit_events: int = 0
    confirmations: int = 0


def unused_clients():
    now = timezone.now()
    never_used_before = now - timedelta(hours=settings.MCP_UNUSED_CLIENT_GRACE_HOURS)
    idle_before = now - timedelta(days=settings.MCP_IDLE_CLIENT_DAYS)
    app = OuterRef("application_id")
    return (
        McpClient.objects.annotate(
            has_access=Exists(AccessToken.objects.filter(application_id=app)),
            has_refresh=Exists(RefreshToken.objects.filter(application_id=app)),
            has_grant=Exists(Grant.objects.filter(application_id=app)),
        )
        .filter(has_access=False, has_refresh=False, has_grant=False)
        .filter(
            Q(last_used_at__isnull=True, registered_at__lt=never_used_before)
            | Q(last_used_at__lt=idle_before)
        )
        .select_related("application")
    )


def run(*, dry_run: bool = False) -> CleanupReport:
    report = CleanupReport()
    now = timezone.now()
    counters = McpRateCounter.objects.filter(window_start__lt=now - timedelta(days=1))
    events = McpAuditEvent.objects.filter(
        created_at__lt=now - timedelta(days=settings.MCP_AUDIT_RETENTION_DAYS)
    )
    confirmations = McpConfirmation.objects.filter(expires_at__lt=now - timedelta(days=1))
    if dry_run:
        report.confirmations = confirmations.count()
        report.clients = unused_clients().count()
        report.rate_counters = counters.count()
        report.audit_events = events.count()
        return report

    # Nejdřív prošlé tokeny; klient, kterému tím nezbyl žádný token, a je
    # dlouho nepoužitý, se smaže ve stejném běhu.
    clear_expired()
    report.expired_tokens = "done"
    for candidate_pk in list(unused_clients().values_list("pk", flat=True)):
        with transaction.atomic():
            # Znovu ověřit pod zámkem: klient mohl mezitím získat grant/token.
            client = (
                unused_clients().select_for_update(of=("self",)).filter(pk=candidate_pk).first()
            )
            if client is None:
                continue
            application = client.application
            audit.record(audit.Kind.CLIENT_DELETED, application=application, detail="unused")
            application.delete()
            report.clients += 1
    report.rate_counters, _ = counters.delete()
    report.audit_events, _ = events.delete()
    report.confirmations, _ = confirmations.delete()
    return report
