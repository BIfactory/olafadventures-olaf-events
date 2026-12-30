"""Společný registr MCP nástrojů.

Každý nástroj deklaruje:

* ``required_scope`` - OAuth scope domény (např. ``events:read``),
* ``allowed`` - doménové oprávnění nad uživatelem (výchozí: kdokoli
  přihlášený); nástroj, na který uživatel nemá právo, se mu nenabízí a
  chová se jako neexistující,
* ``input_schema`` - povinně s limity (viz ``validation.check_schema``),
* ``paginated`` - registr doplní vstupy ``cursor``/``limit`` a výstup
  ``nextCursor``; handler použije ``ctx.paginate(...)``,
* ``is_writing`` - zápisový nástroj musí vyžadovat zápisový scope,
* ``domain`` - povinně: kód domény (``events``, ``training``) nebo
  ``core`` u společných nástrojů jádra; scope musí patřit té doméně.

Registr se po inicializaci aplikace zkontroluje celý a uzamkne
(``seal``); pozdější registrace selže.

Handler smí vyhodit ``ToolError`` se zprávou bezpečnou pro model; jakákoli
jiná výjimka se modelu vrátí jen jako obecná chyba.

Registr sdílí OLAF Events i OLAF Training (přes společnou aplikaci
``olaf_mcp``); doménové nástroje se registrují voláním ``register()``
při načtení modulů domény.
"""
from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import domains, pagination
from .validation import check_schema

# Čtecí scope hlavní domény nasazení: whoami, skilly, WWW-Authenticate.
# Doménové nástroje používají scope své domény (``<kód>_domain``).
READ_SCOPE = domains.primary().read_scope
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024


class ToolError(Exception):
    """Chyba nástroje se zprávou, kterou lze bezpečně vrátit modelu."""

    def __init__(self, message: str, code: str = "tool_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class ToolPermissionDenied(ToolError):
    def __init__(self, message: str = "K této operaci nemáte oprávnění.") -> None:
        super().__init__(message, code="permission_denied")


@dataclass(frozen=True)
class ToolContext:
    user: Any
    scopes: frozenset[str]
    client_name: str
    tool_name: str = ""
    cursor: str | None = None
    limit: int | None = None
    client_id: str = ""
    # Host příchozího MCP požadavku (už ověřený vůči ALLOWED_HOSTS).
    http_host: str = ""
    # Strojové poznámky handleru pro audit (např. preview/confirmed).
    notes: dict = field(default_factory=dict)

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def require(self, condition: bool, message: str | None = None) -> None:
        """Kontrola oprávnění k objektu uvnitř nástroje (fail closed)."""
        if not condition:
            raise ToolPermissionDenied(message) if message else ToolPermissionDenied()

    def paginate(self, items, scope: str = "") -> tuple[list, str | None]:
        """``scope`` váže kurzor i na argumenty dotazu (např. akci, filtr)."""
        return pagination.paginate(
            items,
            scope_key=f"tool:{self.tool_name}:{scope}",
            user_id=self.user.pk,
            cursor=self.cursor,
            limit=self.limit,
        )


def _anyone(ctx: ToolContext) -> bool:
    return True


def _empty_object() -> dict:
    return {"type": "object", "properties": {}, "additionalProperties": False}


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    required_scope: str
    handler: Callable[[ToolContext, dict], dict]
    # Kód domény nástroje nebo ``domains.CORE``; povinné.
    domain: str = ""
    is_writing: bool = False
    input_schema: dict = field(default_factory=_empty_object)
    output_schema: dict | None = None
    allowed: Callable[[ToolContext], bool] = _anyone
    paginated: bool = False
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    destructive: bool = False
    # Společný nástroj jádra (whoami, skilly): stačí čtecí scope kterékoli
    # domény nasazení. Doménové nástroje vyžadují scope své domény.
    any_domain_read: bool = False

    def __post_init__(self) -> None:
        # Příslušnost k doméně a její scope (fail closed); nezávisí na tom,
        # které domény nasazení obsluhuje.
        if not self.domain:
            raise ValueError(f"Tool {self.name!r} must declare its domain")
        if self.domain == domains.CORE:
            if self.name not in domains.CORE_TOOLS or not self.any_domain_read or self.is_writing:
                raise ValueError(f"Core tool {self.name!r} must be a shared read tool")
        else:
            try:
                domain = domains.get_domain(self.domain)
            except domains.DomainConfigError as exc:
                raise ValueError(f"Tool {self.name!r} has an unknown domain") from exc
            if not domains.tool_scope_ok(self, domain):
                raise ValueError(f"Tool {self.name!r} must require a scope of its domain"
                                 + (" (writing: write scope)" if self.is_writing else ""))
        schema = copy.deepcopy(self.input_schema)
        output = copy.deepcopy(self.output_schema)
        if self.paginated:
            props = schema.setdefault("properties", {})
            if "cursor" in props or "limit" in props:
                raise ValueError(f"Tool {self.name!r} must not define cursor/limit itself")
            props["cursor"] = dict(pagination.CURSOR_SCHEMA)
            props["limit"] = dict(pagination.LIMIT_SCHEMA)
            if output is not None:
                output.setdefault("properties", {})["nextCursor"] = {
                    "type": ["string", "null"]
                }
        check_schema(schema, strict=True)
        if output is not None:
            check_schema(output, strict=False)
        object.__setattr__(self, "input_schema", schema)
        object.__setattr__(self, "output_schema", output)

    def descriptor(self) -> dict:
        data = {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": not self.is_writing,
                "destructiveHint": self.destructive,
                "idempotentHint": not self.is_writing,
                "openWorldHint": False,
            },
        }
        if self.output_schema is not None:
            data["outputSchema"] = self.output_schema
        return data


REGISTRY: dict[str, Tool] = {}
_sealed = False


def seal() -> None:
    """Uzamkne registr po inicializaci aplikace (``OlafMcpConfig.ready``)."""
    global _sealed
    _sealed = True


def register(tool: Tool) -> Tool:
    if _sealed:
        raise RuntimeError(f"MCP tool registry is sealed; cannot register {tool.name!r}")
    if not isinstance(tool, Tool):
        raise TypeError("Only Tool instances can be registered")
    if tool.name in REGISTRY:
        raise ValueError(f"Tool {tool.name!r} is already registered")
    REGISTRY[tool.name] = tool
    return tool


def is_available(tool: Tool, ctx: ToolContext) -> bool:
    """Scope i doménové oprávnění; chyba v ``allowed`` znamená odepřít."""
    current = {d.code: d for d in domains.configured()}
    if tool.domain == domains.CORE:
        if (tool.name not in domains.CORE_TOOLS or not tool.any_domain_read or tool.is_writing
                or not domains.readable_codes(ctx.scopes)):
            return False
    elif tool.domain not in current or not domains.tool_scope_ok(tool, current[tool.domain]):
        return False  # nástroj domény, kterou nasazení neobsluhuje
    elif tool.required_scope not in ctx.scopes:
        return False
    try:
        return bool(tool.allowed(ctx))
    except Exception:
        return False


def available_tools(ctx: ToolContext) -> list[Tool]:
    return [tool for tool in sorted(REGISTRY.values(), key=lambda t: t.name) if is_available(tool, ctx)]


def _whoami(ctx: ToolContext, arguments: dict) -> dict:
    user = ctx.user
    return {
        "name": user.display_name or user.get_full_name(),
        "client": ctx.client_name,
        "scopes": sorted(ctx.scopes),
    }


WHOAMI = register(
    Tool(
        name="whoami",
        title="Kdo jsem",
        description=(
            f"Vrátí jméno přihlášeného uživatele {domains.primary().title}, "
            "název připojeného klienta a udělená oprávnění (scope)."
        ),
        required_scope=READ_SCOPE,
        domain=domains.CORE,
        any_domain_read=True,
        handler=_whoami,
        output_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "client": {"type": "string"},
                "scopes": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "client", "scopes"],
            "additionalProperties": False,
        },
    )
)
