"""OAuth 2.1 autorizační server pro MCP nad django-oauth-toolkit.

Knihovna řeší protokol (PKCE, tokeny, rotaci, metadata). Tady jsou jen
zpřísnění pro OLAF:

* povolené granty jen ``authorization_code`` + ``refresh_token``,
* dynamická registrace klientů (RFC 7591) s validací metadat a limitem,
* redirect URI jen https, http jen na loopback IP (RFC 8252),
* token musí být vydaný pro náš chráněný zdroj (RFC 8707),
* souhlasová stránka v češtině, bez možnosti vložení do rámu.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from django import forms
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views import AuthorizationView, RevokeTokenView, TokenView
from oauth2_provider.views.dynamic_client_registration import (
    DynamicClientRegistrationView,
)

from . import audit, domains, ratelimit
from .models import McpClient
from .server import parse_json

ALLOWED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})
ALLOWED_AUTH_METHODS = frozenset({"none", "client_secret_basic", "client_secret_post"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
MAX_REDIRECT_URIS = 5
MAX_URI_LENGTH = 512
MAX_CLIENT_NAME_LENGTH = 100
MAX_REGISTRATION_BODY = 16 * 1024
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def validate_mcp_resource(request_uri: str, audiences) -> bool:
    """RFC 8707: token platí jen pro kanonickou adresu /mcp.

    Porovnává se přesně s ``MCP_RESOURCE_URL`` z konfigurace, ne s adresou
    požadavku - za reverzní proxy může Django vidět jiné schéma.
    """
    return list(audiences or []) == [settings.MCP_RESOURCE_URL]


class McpOAuth2Validator(OAuth2Validator):
    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        if grant_type not in ALLOWED_GRANT_TYPES:
            return False
        return super().validate_grant_type(client_id, grant_type, client, request, *args, **kwargs)

    def validate_response_type(self, client_id, response_type, client, request, *args, **kwargs):
        if response_type != "code":
            return False
        return super().validate_response_type(
            client_id, response_type, client, request, *args, **kwargs
        )


def is_allowed_redirect_uri(uri: object) -> bool:
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI_LENGTH:
        return False
    if _CONTROL_CHARS.search(uri) or " " in uri:
        return False
    try:
        parts = urlsplit(uri)
        hostname = parts.hostname
        parts.port  # noqa: B018 - neplatný port vyhodí ValueError
    except ValueError:
        return False
    if parts.fragment or "#" in uri or parts.username or parts.password or "@" in parts.netloc:
        return False
    if not hostname or "*" in hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and hostname in LOOPBACK_HOSTS


def _too_many(description: str, retry_after: int) -> JsonResponse:
    response = JsonResponse({"error": "slow_down", "error_description": description}, status=429)
    response["Retry-After"] = str(retry_after)
    response["Cache-Control"] = "no-store"
    return response


def _registration_error(description: str, status: int = 400) -> JsonResponse:
    response = JsonResponse(
        {"error": "invalid_client_metadata", "error_description": description}, status=status
    )
    response["Cache-Control"] = "no-store"
    return response


def validate_registration_metadata(data: object) -> str | None:
    """Vrátí popis chyby, nebo None, pokud metadata vyhovují."""
    if not isinstance(data, dict):
        return "Body must be a JSON object."
    grant_types = data.get("grant_types", ["authorization_code"])
    if (
        not isinstance(grant_types, list)
        or not grant_types
        or not all(isinstance(g, str) for g in grant_types)
        or not set(grant_types) <= ALLOWED_GRANT_TYPES
        or "authorization_code" not in grant_types
    ):
        return "grant_types must be authorization_code (optionally with refresh_token)."
    response_types = data.get("response_types", ["code"])
    if response_types != ["code"]:
        return "response_types must be [\"code\"]."
    auth_method = data.get("token_endpoint_auth_method", "client_secret_basic")
    if auth_method not in ALLOWED_AUTH_METHODS:
        return "Unsupported token_endpoint_auth_method."
    redirect_uris = data.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not 1 <= len(redirect_uris) <= MAX_REDIRECT_URIS
        or not all(is_allowed_redirect_uri(u) for u in redirect_uris)
    ):
        return (
            "redirect_uris must contain 1-5 https URIs or http loopback "
            "(127.0.0.1, [::1]) URIs without fragment or credentials."
        )
    client_name = data.get("client_name", "")
    if not isinstance(client_name, str) or len(client_name) > MAX_CLIENT_NAME_LENGTH:
        return "client_name must be a string of at most 100 characters."
    if _CONTROL_CHARS.search(client_name):
        return "client_name must not contain control characters."
    return None


class McpClientRegistrationView(DynamicClientRegistrationView):
    """RFC 7591 registrace s přísnější validací a limitem na IP adresu.

    Správa registrace (RFC 7592) se nevystavuje: odpověď neobsahuje
    ``registration_access_token`` ani ``registration_client_uri``, takže
    klient nemůže metadata později změnit mimo tuto validaci.
    """

    def post(self, request, *args, **kwargs):
        content_type = request.META.get("CONTENT_TYPE", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _registration_error("Content-Type must be application/json.", status=415)
        if len(request.body) > MAX_REGISTRATION_BODY:
            return _registration_error("Registration body too large.", status=413)
        ip_key = ratelimit.ip_key("dcr", request)
        if not ratelimit.peek(ip_key, settings.MCP_DCR_RATE_PER_HOUR, 3600).allowed or not (
            ratelimit.peek("dcr:global", settings.MCP_DCR_GLOBAL_PER_HOUR, 3600).allowed
        ):
            return _too_many("Too many registrations.", 3600)
        try:
            data = parse_json(request.body or b"null")
        except (ValueError, UnicodeDecodeError):
            return _registration_error("Body must be valid JSON.")
        problem = validate_registration_metadata(data)
        if problem:
            return _registration_error(problem)
        # Do limitu se počítají jen platné registrace: na IP adresu a globálně
        # (strop proti zahlcení DB i při mnoha adresách).
        per_ip = ratelimit.hit(ip_key, settings.MCP_DCR_RATE_PER_HOUR, 3600)
        overall = ratelimit.hit("dcr:global", settings.MCP_DCR_GLOBAL_PER_HOUR, 3600)
        if not per_ip.allowed or not overall.allowed:
            if overall.count == settings.MCP_DCR_GLOBAL_PER_HOUR + 1:
                # Jen jednou za okno: vyčerpaný globální strop je signál pro provoz.
                audit.record(audit.Kind.RATE_LIMITED, outcome=audit.Outcome.DENIED, detail="dcr")
            return _too_many(
                "Too many registrations.", max(per_ip.retry_after, overall.retry_after)
            )
        # Klient se nikdy neváže na případnou session v prohlížeči
        # (registrace je anonymní, vlastníka klient nemá).
        request.user = AnonymousUser()
        with transaction.atomic():
            # Klient vznikne jen spolu s evidencí (jinak by ho úklid neviděl).
            response = super().post(request, *args, **kwargs)
            if response.status_code == 201:
                payload = json.loads(response.content)
                payload.pop("registration_access_token", None)
                payload.pop("registration_client_uri", None)
                application = Application.objects.get(client_id=payload["client_id"])
                McpClient.objects.create(application=application)
                # Registrační token (RFC 7592) nevydáváme - rovnou ho zneplatníme.
                AccessToken.objects.filter(application=application, user__isnull=True).delete()
                response = JsonResponse(payload, status=201)
        if response.status_code == 201:
            audit.record(audit.Kind.CLIENT_REGISTERED, application=application)
        response["Cache-Control"] = "no-store"
        return response


def registration_management_disabled(request, client_id: str):
    """RFC 7592 není podporováno (jen kvůli reverse() v knihovně)."""
    return HttpResponse(status=404)


def _redirect_host(uri: str) -> str:
    """Cíl přesměrování k zobrazení: hostitel v punycode (bez homoglyfů)."""
    try:
        parts = urlsplit(uri or "")
        port = parts.port
        host = (parts.hostname or "").encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return ""
    if not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


class McpAuthorizationView(AuthorizationView):
    """Souhlasová stránka. Nepřihlášený uživatel dostane výzvu k přihlášení.

    Přihlašování se nemění: uživatel se přihlásí ve webové aplikaci OLAF
    (session cookie) a souhlas pak obnoví. ``resource`` musí odpovídat
    našemu MCP endpointu (RFC 8707), jinak požadavek odmítneme hned.
    """

    template_name = "oauth2_provider/authorize.html"

    def dispatch(self, request, *args, **kwargs):
        # Souhlas se vyžaduje vždy: knihovna by jinak přes ?approval_prompt=auto
        # potichu schválila klienta, kterému uživatel už dříve souhlas dal.
        if "approval_prompt" in request.GET:
            query = request.GET.copy()
            del query["approval_prompt"]
            request.GET = query
        params = request.POST if request.method == "POST" else request.GET
        if params.getlist("resource") != [settings.MCP_RESOURCE_URL]:
            response = render(
                request,
                "olaf_mcp/error.html",
                {
                    "title": "Neplatný požadavek na připojení",
                    "message": f"Aplikace nežádá o přístup k MCP serveru {domains.primary().title}.",
                },
                status=400,
            )
            return self._harden(response)
        client_id = params.get("client_id", "")
        if Application.objects.filter(client_id=client_id, skip_authorization=True).exists():
            # Souhlas se nesmí přeskočit ani u aplikací založených v adminu.
            response = render(
                request,
                "olaf_mcp/error.html",
                {
                    "title": "Neplatný požadavek na připojení",
                    "message": "Tato aplikace se k MCP serveru připojit nemůže.",
                },
                status=400,
            )
            return self._harden(response)
        if not request.user.is_authenticated:
            # Návratová adresa po přihlášení: základ jen z konfigurace.
            next_url = f"{settings.API_PUBLIC_URL.rstrip('/')}{request.get_full_path()}"
            response = render(
                request,
                "olaf_mcp/login_required.html",
                {
                    "login_url": (
                        f"{settings.FRONTEND_URL.rstrip('/')}/login?"
                        + urlencode({"next": next_url})
                    ),
                    "continue_url": request.get_full_path(),
                },
            )
            return self._harden(response)
        return self._harden(super().dispatch(request, *args, **kwargs))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        params = self.request.POST if self.request.method == "POST" else self.request.GET
        context["redirect_host"] = _redirect_host(params.get("redirect_uri", ""))
        form = context.get("form")
        requested = (form["scope"].value() if form is not None else "") or ""
        context["scope_choices"] = [
            (scope, oauth2_settings.SCOPES.get(scope, scope)) for scope in requested.split()
        ]
        return context

    def error_response(self, error, application, **kwargs):
        """Na ``redirect_uri`` se chyba vrací jen po odeslání formuláře (POST).

        Jinak se zobrazí obecná chybová stránka bez údajů z požadavku.
        """
        if self.request.method == "POST":
            return super().error_response(error, application, **kwargs)
        response = render(
            self.request,
            "olaf_mcp/error.html",
            {
                "title": "Neplatný požadavek na připojení",
                "message": (
                    "Požadavek aplikace nelze zpracovat. "
                    "Zkuste připojení v aplikaci zahájit znovu."
                ),
            },
            status=400,
        )
        return self._harden(response)

    def post(self, request, *args, **kwargs):
        """Uživatel může schválit jen část požadovaných scope."""
        client_id = request.POST.get("client_id", "")
        application = Application.objects.filter(client_id=client_id).first()
        # Stejný výklad jako AllowForm knihovny ("false", "0", "" = zamítnutí).
        allow = forms.BooleanField(required=False).to_python(request.POST.get("allow"))
        if allow:
            requested = request.POST.get("scope", "").split()
            chosen = set(request.POST.getlist("scope_choice"))
            granted = [scope for scope in requested if scope in chosen]
            if not granted or not chosen <= set(requested):
                response = render(
                    request,
                    "olaf_mcp/error.html",
                    {
                        "title": "Není vybrané žádné oprávnění",
                        "message": (
                            "Vyberte alespoň jedno oprávnění, nebo připojení zamítněte. "
                            "Vraťte se zpět a zkuste to znovu."
                        ),
                    },
                    status=400,
                )
                return self._harden(response)
            post = request.POST.copy()
            post["scope"] = " ".join(granted)
            request.POST = post
        response = super().post(request, *args, **kwargs)
        location = response.get("Location", "") if response.status_code == 302 else ""
        query = parse_qs(urlsplit(location).query) if location else {}
        if allow and "code" in query:
            audit.record(
                audit.Kind.CONSENT_GRANTED,
                user=request.user,
                application=application,
                scopes=request.POST.get("scope", ""),
            )
        elif not allow and application is not None:
            audit.record(
                audit.Kind.CONSENT_DENIED,
                outcome=audit.Outcome.DENIED,
                user=request.user,
                application=application,
            )
        return response

    @staticmethod
    def _harden(response):
        response["Content-Security-Policy"] = "frame-ancestors 'none'"
        response["X-Frame-Options"] = "DENY"
        response["Cache-Control"] = "no-store"
        # same-origin: s no-referrer posílá prohlížeč u formuláře "Origin: null" a CSRF ho odmítne.
        response["Referrer-Policy"] = "same-origin"
        return response


TOKEN_FAILURE_AUDIT_SAMPLE = 5


def _existing_token_application(raw: str):
    """(uživatel, aplikace) živého access nebo refresh tokenu, jinak None."""
    if not raw or len(raw) > 512:
        return None
    checksum = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    for model in (AccessToken, RefreshToken):
        token = (
            model.objects.select_related("user", "application")
            .filter(token_checksum=checksum)
            .first()
        )
        if token is not None and token.application_id:
            return token.user, token.application
    return None


def _token_from_body(body: bytes):
    try:
        raw = json.loads(body).get("access_token")
    except (ValueError, AttributeError):
        return None
    if not raw:
        return None
    checksum = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return AccessToken.objects.select_related("application", "user").filter(
        token_checksum=checksum
    ).first()


class McpTokenView(TokenView):
    """Token endpoint s limitem na IP adresu a auditem (bez tokenů v auditu)."""

    def post(self, request, *args, **kwargs):
        limit = ratelimit.hit(
            ratelimit.ip_key("token", request), settings.MCP_TOKEN_RATE_PER_MINUTE, 60
        )
        if not limit.allowed:
            return _too_many("Too many token requests.", limit.retry_after)
        grant_type = request.POST.get("grant_type", "")
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            token = _token_from_body(response.content)
            if token is not None:
                kind = (
                    audit.Kind.TOKEN_REFRESHED
                    if grant_type == "refresh_token"
                    else audit.Kind.TOKEN_ISSUED
                )
                audit.record(
                    kind, user=token.user, application=token.application, scopes=token.scope
                )
                McpClient.objects.filter(application_id=token.application_id).update(
                    last_used_at=timezone.now()
                )
        elif limit.count <= TOKEN_FAILURE_AUDIT_SAMPLE:
            # Neověřený provoz: auditují se jen první neúspěchy v okně na IP.
            try:
                error = str(json.loads(response.content).get("error", ""))
            except (ValueError, AttributeError):
                error = ""
            application = Application.objects.filter(
                client_id=request.POST.get("client_id", "")[:100]
            ).first()
            audit.record(
                audit.Kind.TOKEN_FAILED,
                outcome=audit.Outcome.ERROR,
                application=application,
                detail=re.sub(r"[^a-z_]", "", error.lower())[:64],
            )
        return response


class McpRevokeTokenView(RevokeTokenView):
    def post(self, request, *args, **kwargs):
        limit = ratelimit.hit(
            ratelimit.ip_key("revoke", request), settings.MCP_TOKEN_RATE_PER_MINUTE, 60
        )
        if not limit.allowed:
            return _too_many("Too many requests.", limit.retry_after)
        existing = _existing_token_application(request.POST.get("token", ""))
        response = super().post(request, *args, **kwargs)
        # RFC 7009 vrací 200 i pro neznámý token: audituje se jen skutečné odvolání.
        claimed = request.POST.get("client_id")
        if existing is not None and claimed and claimed != existing[1].client_id:
            existing = None
        if response.status_code == 200 and existing is not None:
            audit.record(audit.Kind.TOKEN_REVOKED, user=existing[0], application=existing[1])
        return response
