"""Celery úloha pro pravidelný úklid. Plán (beat) se nastavuje až v provozu."""
from celery import shared_task

from . import cleanup


@shared_task(name="olaf_mcp.cleanup")
def mcp_cleanup() -> dict:
    report = cleanup.run()
    return {
        "clients": report.clients,
        "rate_counters": report.rate_counters,
        "audit_events": report.audit_events,
    }
