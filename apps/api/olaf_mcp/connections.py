"""Přehled připojených aplikací a odvolání přístupu uživatelem.

Stránka běží na API doméně stejně jako souhlas (session cookie z webové
aplikace OLAF) a je za vypínačem MCP_ENABLED (prefix /oauth/).
"""
from __future__ import annotations

from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken
from oauth2_provider.settings import oauth2_settings

from . import audit
from .models import McpClient


def _harden(response):
    response["Content-Security-Policy"] = "frame-ancestors 'none'"
    response["X-Frame-Options"] = "DENY"
    response["Cache-Control"] = "no-store"
    # same-origin: s no-referrer posílá prohlížeč u formuláře "Origin: null" a CSRF ho odmítne.
    response["Referrer-Policy"] = "same-origin"
    return response


def _login_prompt_for(request, continue_url: str):
    return _harden(
        render(
            request,
            "olaf_mcp/login_required.html",
            {
                "login_url": f"{settings.FRONTEND_URL.rstrip('/')}/login",
                "continue_url": continue_url,
            },
        )
    )


def _login_prompt(request):
    return _login_prompt_for(request, reverse("olaf_mcp:connections"))


def active_connections(user) -> list[dict]:
    """Aplikace, které mají pro uživatele platný access nebo refresh token."""
    now = timezone.now()
    apps: dict[int, dict] = {}

    def entry(application):
        return apps.setdefault(
            application.pk,
            {"application": application, "scopes": set(), "since": None},
        )

    access_tokens = AccessToken.objects.filter(user=user, expires__gt=now).select_related(
        "application"
    )
    refresh_tokens = RefreshToken.objects.filter(user=user, revoked__isnull=True).select_related(
        "application", "access_token"
    )
    for token in access_tokens:
        if token.application_id is None:
            continue
        item = entry(token.application)
        item["scopes"].update(token.scope.split())
        item["since"] = min(filter(None, [item["since"], token.created]))
    for refresh in refresh_tokens:
        item = entry(refresh.application)
        if refresh.access_token is not None:
            item["scopes"].update(refresh.access_token.scope.split())
        item["since"] = min(filter(None, [item["since"], refresh.created]))

    last_used = dict(
        McpClient.objects.filter(application_id__in=apps).values_list(
            "application_id", "last_used_at"
        )
    )
    result = []
    for app_id, item in apps.items():
        result.append(
            {
                "id": app_id,
                "name": item["application"].name or "bez názvu",
                "scopes": [
                    oauth2_settings.SCOPES.get(scope, scope) for scope in sorted(item["scopes"])
                ],
                "since": item["since"],
                "last_used": last_used.get(app_id),
            }
        )
    result.sort(key=lambda row: row["name"].lower())
    return result


def connections(request):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    if not request.user.is_authenticated:
        return _login_prompt(request)
    return _harden(
        render(
            request,
            "olaf_mcp/connections.html",
            {
                "connections": active_connections(request.user),
                "revoked": request.GET.get("odvolano") == "1",
            },
        )
    )


def revoke_connection(user, application) -> int:
    """Odvolá veškerý přístup aplikace k účtu uživatele. Vrátí počet tokenů."""
    with transaction.atomic():
        count = 0
        for refresh in RefreshToken.objects.filter(
            user=user, application=application, revoked__isnull=True
        ):
            refresh.revoke()
            count += 1
        deleted, _ = AccessToken.objects.filter(user=user, application=application).delete()
        Grant.objects.filter(user=user, application=application).delete()
    return count + deleted


def revoke(request, application_id: int):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not request.user.is_authenticated:
        return _login_prompt(request)
    application = Application.objects.filter(pk=application_id).first()
    if application is None or not any(
        row["id"] == application.pk for row in active_connections(request.user)
    ):
        raise Http404
    revoke_connection(request.user, application)
    audit.record(audit.Kind.CONNECTION_REVOKED, user=request.user, application=application)
    return _harden(HttpResponseRedirect(f"{reverse('olaf_mcp:connections')}?odvolano=1"))
