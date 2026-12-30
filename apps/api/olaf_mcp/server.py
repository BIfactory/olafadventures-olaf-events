"""Minimální MCP server: Streamable HTTP, bezstavový, odpovědi v JSON.

Implementuje handshake verze protokolu 2025-03-26, 2025-06-18 a 2025-11-25:
``initialize``, ``notifications/initialized``, ``ping``, ``tools/list`` a
``tools/call``. Server nevydává ``Mcp-Session-Id`` ani SSE stream (GET vrací
405). Klient nové bezstavové verze 2026-07-28 nejdřív zkouší
``server/discover``; na chybu -32601 přejde na handshake.

Autentizace je výhradně Bearer token z OAuth serveru (``olaf_mcp.oauth``);
session cookie se ignoruje.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from oauth2_provider.oauth2_backends import get_oauthlib_core

from . import audit, domains, pagination, ratelimit, skills
from .models import McpClient
from .tools import REGISTRY, ToolContext, ToolError, available_tools, is_available
from .validation import ValidationError, validate

TOOLS_PAGE_SIZE = 50
AUTH_FAILURE_LOG_SAMPLE = 5
LAST_USED_RESOLUTION = timedelta(hours=1)

logger = logging.getLogger("olaf_mcp")

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MAX_BODY_BYTES = 1024 * 1024

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def _resource_metadata_url() -> str:
    return f"{settings.API_PUBLIC_URL.rstrip('/')}/.well-known/oauth-protected-resource/mcp"


def _reject_constant(name: str):
    raise ValueError(f"non-finite number {name}")


def parse_json(body: bytes):
    """json.loads bez NaN/Infinity; hluboké zanoření = chyba parsování."""
    try:
        return json.loads(body, parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc


def _server_info() -> dict:
    domain = domains.primary()
    return {"name": domain.server_name, "title": domain.title, "version": "0.1.0"}


def _www_authenticate(error: str | None = None, scope: str | None = None) -> str:
    scope = scope or " ".join(domains.read_scopes())
    parts = []
    if error:
        parts.append(f'error="{error}"')
    parts.append(f'scope="{scope}"')
    parts.append(f'resource_metadata="{_resource_metadata_url()}"')
    return "Bearer " + ", ".join(parts)


def _auth_error(status: int, error: str | None, scope: str | None = None) -> HttpResponse:
    response = HttpResponse(status=status)
    response["WWW-Authenticate"] = _www_authenticate(error, scope)
    return response


def _no_store(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "no-store"
    return response


def _rpc_result(request_id, result: dict) -> JsonResponse:
    return _no_store(JsonResponse({"jsonrpc": "2.0", "id": request_id, "result": result}))


def _rpc_error(request_id, code: int, message: str, status: int = 200) -> JsonResponse:
    payload = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    return _no_store(JsonResponse(payload, status=status))


def _authenticate(request):
    """Vrátí (access_token, None), nebo (None, odpověď 401)."""
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if not header.lower().startswith("bearer "):
        return None, _auth_error(401, None)
    valid, oauth_request = get_oauthlib_core().verify_request(request, scopes=[])
    token = getattr(oauth_request, "access_token", None) if valid else None
    if token is None:
        reason = "invalid"
    elif token.user_id is None:
        reason = "no_user"
    elif list(token.resource or []) != [settings.MCP_RESOURCE_URL]:
        reason = "wrong_resource"
    elif not token.user.is_active:
        reason = "inactive_user"
    else:
        return token, None
    return None, _rejected(request, reason)


def _rejected(request, reason: str) -> HttpResponse:
    """Odmítnutý token: limit na IP a vzorkovaný log (do DB nic).

    Neověřené pokusy se do auditu nezapisují, aby nešlo zahltit databázi;
    do logu jde jen prvních několik v okně (pro monitoring), bez tokenu.
    """
    result = ratelimit.hit(
        ratelimit.ip_key("mcpauth", request), settings.MCP_AUTH_FAILURE_RATE_PER_MINUTE, 60
    )
    if result.count <= AUTH_FAILURE_LOG_SAMPLE:
        logger.warning("MCP bearer token rejected (reason=%s)", reason)
    if not result.allowed:
        response = HttpResponse(status=429)
        response["Retry-After"] = str(result.retry_after)
        return response
    return _auth_error(401, "invalid_token")


def _touch_client(application_id) -> None:
    """Zaznamená poslední použití klienta nejvýše jednou za hodinu."""
    now = timezone.now()
    McpClient.objects.filter(application_id=application_id).filter(
        Q(last_used_at__isnull=True) | Q(last_used_at__lt=now - LAST_USED_RESOLUTION)
    ).update(last_used_at=now)


def _rate_limited(token) -> HttpResponse | None:
    result = ratelimit.hit(
        f"call:u{token.user_id}:a{token.application_id}",
        settings.MCP_CALL_RATE_PER_MINUTE,
        60,
    )
    if result.allowed:
        return None
    if result.count == settings.MCP_CALL_RATE_PER_MINUTE + 1:
        audit.record(
            audit.Kind.RATE_LIMITED,
            outcome=audit.Outcome.DENIED,
            user=token.user,
            application=token.application,
            detail="mcp_calls",
        )
    response = HttpResponse(status=429)
    response["Retry-After"] = str(result.retry_after)
    return response


def _accepts_json(request) -> bool:
    accept = request.META.get("HTTP_ACCEPT", "")
    if not accept:
        return True
    media = {part.split(";")[0].strip().lower() for part in accept.split(",")}
    return bool(media & {"application/json", "application/*", "*/*"})


@csrf_exempt
def mcp_endpoint(request):
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    # DNS rebinding: hlavička Origin, pokud je přítomná, musí být povolená.
    origin = request.META.get("HTTP_ORIGIN")
    if origin is not None and origin not in settings.MCP_ALLOWED_ORIGINS:
        return HttpResponse(status=403)

    token, error_response = _authenticate(request)
    if error_response is not None:
        return error_response
    limited = _rate_limited(token)
    if limited is not None:
        return limited
    if token.application_id:
        _touch_client(token.application_id)

    version_header = request.META.get("HTTP_MCP_PROTOCOL_VERSION")
    if version_header is not None and version_header not in SUPPORTED_PROTOCOL_VERSIONS:
        return _rpc_error(None, INVALID_REQUEST, "Unsupported MCP-Protocol-Version", status=400)

    content_type = request.META.get("CONTENT_TYPE", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return HttpResponse(status=415)
    if not _accepts_json(request):
        return HttpResponse(status=406)
    if len(request.body) > MAX_BODY_BYTES:
        return HttpResponse(status=413)

    try:
        message = parse_json(request.body)
    except (ValueError, UnicodeDecodeError):
        return _rpc_error(None, PARSE_ERROR, "Parse error", status=400)

    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _rpc_error(None, INVALID_REQUEST, "Invalid request", status=400)

    method = message.get("method")
    if method is None:
        # Odpověď klienta na požadavek serveru - server žádné neposílá.
        if "result" in message or "error" in message:
            return HttpResponse(status=202)
        return _rpc_error(message.get("id"), INVALID_REQUEST, "Invalid request", status=400)
    if not isinstance(method, str):
        return _rpc_error(message.get("id"), INVALID_REQUEST, "Invalid request", status=400)

    if "id" not in message:
        # Notifikace (např. notifications/initialized) - jen potvrdit.
        return HttpResponse(status=202)

    request_id = message["id"]
    if not isinstance(request_id, str | int) or isinstance(request_id, bool):
        return _rpc_error(None, INVALID_REQUEST, "Invalid request id", status=400)

    params = message.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _rpc_error(request_id, INVALID_PARAMS, "params must be an object")

    scopes = frozenset((token.scope or "").split())
    try:
        return _dispatch(request_id, method, params, token, scopes, request.get_host())
    except Exception:  # modelu se nikdy nevrací text výjimky
        logger.exception("MCP request failed (method=%s)", method)
        return _rpc_error(request_id, INTERNAL_ERROR, "Internal error")


def _dispatch(request_id, method: str, params: dict, token, scopes: frozenset[str], host=""):
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = (
            requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        )
        return _rpc_result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": _server_info(),
                "instructions": f"MCP server aplikace {domains.primary().title}.",
            },
        )
    if method == "ping":
        return _rpc_result(request_id, {})
    if method == "tools/list":
        return _list_tools(request_id, params, token, scopes)
    if method == "tools/call":
        return _call_tool(request_id, params, token, scopes, host)
    if method == "prompts/list":
        return _list_prompts(request_id, params, token, scopes)
    if method == "prompts/get":
        return _get_prompt(request_id, params, token, scopes)
    return _rpc_error(request_id, METHOD_NOT_FOUND, "Method not found")


def _context(
    token, scopes, tool_name: str = "", arguments: dict | None = None, host: str = ""
) -> ToolContext:
    arguments = arguments or {}
    return ToolContext(
        user=token.user,
        scopes=scopes,
        client_name=token.application.name if token.application_id else "",
        tool_name=tool_name,
        cursor=arguments.get("cursor"),
        limit=arguments.get("limit"),
        client_id=token.application.client_id if token.application_id else "",
        http_host=host,
    )


def _list_tools(request_id, params: dict, token, scopes):
    tools = available_tools(_context(token, scopes))
    try:
        page, next_cursor = pagination.paginate(
            tools,
            scope_key="tools/list",
            user_id=token.user_id,
            cursor=params.get("cursor"),
            limit=TOOLS_PAGE_SIZE,
        )
    except pagination.InvalidCursor:
        return _rpc_error(request_id, INVALID_PARAMS, "Invalid cursor")
    result = {"tools": [tool.descriptor() for tool in page]}
    if next_cursor:
        result["nextCursor"] = next_cursor
    return _rpc_result(request_id, result)


def _list_prompts(request_id, params: dict, token, scopes):
    """Skilly jako MCP prompty: jen publikované verze dostupné uživateli."""
    versions = skills.available_versions(token.user, scopes)
    try:
        page, next_cursor = pagination.paginate(
            versions,
            scope_key="prompts/list",
            user_id=token.user_id,
            cursor=params.get("cursor"),
            limit=TOOLS_PAGE_SIZE,
        )
    except pagination.InvalidCursor:
        return _rpc_error(request_id, INVALID_PARAMS, "Invalid cursor")
    result = {"prompts": [skills.prompt_descriptor(v) for v in page]}
    if next_cursor:
        result["nextCursor"] = next_cursor
    return _rpc_result(request_id, result)


def _get_prompt(request_id, params: dict, token, scopes):
    name = params.get("name")
    arguments = params.get("arguments")
    version = skills.get_available(token.user, scopes, name)

    def log(outcome, detail=""):
        audit.record(
            audit.Kind.PROMPT_READ,
            outcome=outcome,
            user=token.user,
            application=token.application,
            # Kód jen u dostupného skillu; jinak se vstup klienta neukládá.
            tool=version.skill.code if version is not None else "",
            scopes=scopes,
            detail=detail,
        )

    if version is None:
        log(audit.Outcome.DENIED, "unknown_prompt")
        return _rpc_error(request_id, INVALID_PARAMS, "Unknown prompt")
    if arguments not in (None, {}):
        # Skilly zatím nemají argumenty.
        log(audit.Outcome.ERROR, "input_invalid")
        return _rpc_error(request_id, INVALID_PARAMS, "This prompt takes no arguments")
    log(audit.Outcome.OK)
    return _rpc_result(request_id, skills.prompt_result(version))


def _tool_error(request_id, message: str) -> JsonResponse:
    """Chyba provedení nástroje (isError), aby se model mohl opravit."""
    return _rpc_result(
        request_id, {"content": [{"type": "text", "text": message}], "isError": True}
    )


def _call_tool(request_id, params: dict, token, scopes: frozenset[str], host: str = ""):
    name = params.get("name")
    tool = REGISTRY.get(name) if isinstance(name, str) else None
    arguments = params.get("arguments", {})
    if arguments is None:
        arguments = {}
    if tool is None or not is_available(tool, _context(token, scopes, tool.name)):
        # Nástroj mimo scope nebo oprávnění se chová jako neexistující.
        return _rpc_error(request_id, INVALID_PARAMS, "Unknown tool")
    if not isinstance(arguments, dict):
        return _rpc_error(request_id, INVALID_PARAMS, "arguments must be an object")

    kind = audit.Kind.TOOL_WRITE if tool.is_writing else audit.Kind.TOOL_READ

    context = _context(token, scopes, tool.name, arguments, host)

    def log(outcome, detail=""):
        detail = detail or context.notes.get("audit_detail", "")
        audit.record(
            kind,
            outcome=outcome,
            user=token.user,
            application=token.application,
            tool=tool.name,
            scopes=scopes,
            detail=detail,
        )

    try:
        validate(tool.input_schema, arguments)
    except ValidationError as exc:
        log(audit.Outcome.ERROR, "input_invalid")
        return _tool_error(request_id, f"Neplatný vstup: {exc.path} {exc.problem}.")

    try:
        data = tool.handler(context, arguments)
    except pagination.InvalidCursor:
        log(audit.Outcome.ERROR, "invalid_cursor")
        return _tool_error(request_id, "Neplatný nebo prošlý kurzor stránkování.")
    except ToolError as exc:
        outcome = audit.Outcome.DENIED if exc.code == "permission_denied" else audit.Outcome.ERROR
        log(outcome, exc.code)
        return _tool_error(request_id, exc.message)
    except Exception:
        log(audit.Outcome.ERROR, "internal_error")
        raise

    if tool.output_schema is not None:
        try:
            validate(tool.output_schema, data)
        except ValidationError:
            log(audit.Outcome.ERROR, "output_invalid")
            logger.error("MCP tool %s returned data not matching its outputSchema", tool.name)
            return _rpc_error(request_id, INTERNAL_ERROR, "Internal error")

    text = json.dumps(data, ensure_ascii=False)
    if len(text.encode("utf-8")) > tool.max_output_bytes:
        log(audit.Outcome.ERROR, "output_too_large")
        return _tool_error(
            request_id,
            "Výsledek je příliš velký. Použijte stránkování (limit, cursor) nebo užší dotaz.",
        )
    log(audit.Outcome.OK)
    return _rpc_result(
        request_id,
        {
            "content": [{"type": "text", "text": text}],
            "structuredContent": data,
            "isError": False,
        },
    )
