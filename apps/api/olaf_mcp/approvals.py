"""Stránka, na které uživatel v OLAF schválí nebo odmítne změnu navrženou přes MCP.

Běží na API doméně stejně jako souhlas s připojením (session cookie
z webové aplikace OLAF, CSRF) a je za vypínačem MCP_ENABLED (prefix
/oauth/). Je to obyčejné Django view: OAuth tokeny MCP ani API tokeny
aplikace se zde jako přihlášení neuznávají, takže schválení nemůže
provést AI klient, ale jen přihlášený uživatel.
"""
from __future__ import annotations

from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import render

from . import audit, confirmations
from .connections import _harden, _login_prompt_for


def confirmation_page(request, public_id: str):
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    if not request.user.is_authenticated:
        return _login_prompt_for(request, request.get_full_path())
    confirmation = confirmations.pending_for(request.user, public_id)
    if request.method == "GET":
        if confirmation is None:
            return _harden(_finished(request, None, status=404))
        return _harden(
            render(request, "olaf_mcp/confirmation.html", {"confirmation": confirmation})
        )

    decision = request.POST.get("decision")
    if decision not in ("approve", "reject"):
        raise Http404
    approve = decision == "approve"
    if confirmation is None or not confirmations.decide(request.user, public_id, approve=approve):
        return _harden(_finished(request, None, status=404))
    audit.record(
        audit.Kind.CONFIRMATION_APPROVED if approve else audit.Kind.CONFIRMATION_REJECTED,
        user=request.user,
        client_id=confirmation.client_id,
        tool=confirmation.tool,
        detail=f"confirmation:{confirmation.pk}",
    )
    return _harden(_finished(request, approve))


def _finished(request, approved, status=200):
    return render(
        request, "olaf_mcp/confirmation_done.html", {"approved": approved}, status=status
    )
