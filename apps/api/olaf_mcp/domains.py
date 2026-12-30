"""Domény MCP: které aplikace (OLAF Events, OLAF Training) jedna instalace obsluhuje.

Jádro ``olaf_mcp`` (OAuth, registr nástrojů, role, skilly, audit,
potvrzování) je společné. Doménu popisuje modul ``olaf_mcp.<kód>_domain``
s konstantou ``DOMAIN`` (jen data, bez importů Djanga, aby šel načíst
i z ``settings.py``). Seznam domén nasazení určuje ``MCP_DOMAINS``; první
doména je hlavní (název serveru a stránek, scope pro whoami a skilly).

Neznámá nebo chybně popsaná doména zastaví start aplikace (fail closed).
"""
from __future__ import annotations

import importlib
import logging
import re
from dataclasses import dataclass

CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
# Příslušnost společných nástrojů jádra (whoami, skilly); není to doména.
CORE = "core"
# Jediné společné nástroje jádra; jiný nástroj se jako společný registrovat nesmí.
CORE_TOOLS = frozenset({"whoami", "list_skills", "get_skill"})


logger = logging.getLogger("olaf_mcp")


class DomainConfigError(Exception):
    pass


@dataclass(frozen=True)
class McpDomain:
    code: str
    title: str
    server_name: str
    read_scope: str
    write_scope: str
    scope_labels: dict
    # Moduly v balíčku olaf_mcp, které registrují nástroje a role domény.
    modules: tuple[str, ...] = ()
    # Volitelná úprava obsahu skillu domény před doručením, "modul:funkce";
    # modul musí patřit mezi ``modules`` (jádro nezná moduly domén).
    skill_content: str = ""
    # Volitelný vypínač domény, "modul:funkce" bez argumentů vracející bool
    # (např. příznak funkce aplikace, bez dotazů do databáze). Vypnutá doména
    # nedoručuje skilly a její role se nevyhodnocují. Modul musí patřit
    # mezi ``modules``.
    enabled: str = ""


def _hook_ok(domain: McpDomain, hook: str) -> bool:
    module, sep, func = hook.partition(":")
    return not hook or (bool(sep) and bool(func) and module in domain.modules)


def _hook(hook: str):
    module, _, func = hook.partition(":")
    return getattr(importlib.import_module(f"olaf_mcp.{module}"), func, None)


def get_domain(code: str) -> McpDomain:
    if not isinstance(code, str) or not CODE_RE.match(code) or code == CORE:
        raise DomainConfigError(f"Invalid MCP domain code {code!r}")
    try:
        module = importlib.import_module(f"olaf_mcp.{code}_domain")
    except ModuleNotFoundError as exc:
        raise DomainConfigError(f"Unknown MCP domain {code!r}") from exc
    domain = getattr(module, "DOMAIN", None)
    if not isinstance(domain, McpDomain) or domain.code != code:
        raise DomainConfigError(f"MCP domain module for {code!r} is invalid")
    if set(domain.scope_labels) != {domain.read_scope, domain.write_scope}:
        raise DomainConfigError(f"MCP domain {code!r} must label exactly its read and write scope")
    if not _hook_ok(domain, domain.skill_content):
        raise DomainConfigError(f"MCP domain {code!r} skill_content must point into its modules")
    if not _hook_ok(domain, domain.enabled):
        raise DomainConfigError(f"MCP domain {code!r} enabled must point into its modules")
    return domain


def get_domains(codes) -> list[McpDomain]:
    codes = list(codes)
    if not codes or len(set(codes)) != len(codes):
        raise DomainConfigError("MCP_DOMAINS must list at least one domain, without duplicates")
    domains = [get_domain(code) for code in codes]
    scopes = [s for d in domains for s in d.scope_labels]
    if len(set(scopes)) != len(scopes):
        raise DomainConfigError("MCP domains must not share scopes")
    return domains


def oauth_settings(codes) -> dict:
    """Scope, výchozí scope a název chráněného zdroje pro OAUTH2_PROVIDER."""
    domains = get_domains(codes)
    return {
        "OAUTH2_PROTECTED_RESOURCE_NAME": domains[0].title,
        "SCOPES": {scope: label for d in domains for scope, label in d.scope_labels.items()},
        "DEFAULT_SCOPES": [domains[0].read_scope],
    }


def configured() -> list[McpDomain]:
    from django.conf import settings

    return get_domains(settings.MCP_DOMAINS)


def primary() -> McpDomain:
    return configured()[0]


def write_scopes() -> frozenset[str]:
    return frozenset(d.write_scope for d in configured())


def configured_scopes() -> frozenset[str]:
    return frozenset(s for d in configured() for s in d.scope_labels)


def read_scopes() -> list[str]:
    """Čtecí scope všech domén nasazení, hlavní první."""
    return [d.read_scope for d in configured()]


def readable_codes(scopes) -> set[str]:
    """Kódy domén, jejichž čtecí scope token má."""
    return {d.code for d in configured() if d.read_scope in scopes}


def skill_domain(code: str) -> str | None:
    """Doména skillu. Prázdná hodnota patří doméně nasazení jen tehdy, když je
    nakonfigurovaná jediná; při více doménách se takový skill nedoručuje."""
    if code:
        return code
    current = configured()
    return current[0].code if len(current) == 1 else None


def tool_scope_ok(tool, domain: McpDomain) -> bool:
    """Nástroj patří doméně a používá jen její scope; zápis jen zápisový."""
    if tool.domain != domain.code or tool.any_domain_read:
        return False
    if tool.required_scope not in (domain.read_scope, domain.write_scope):
        return False
    return not tool.is_writing or tool.required_scope == domain.write_scope


def role_owned(role, domain: McpDomain) -> bool:
    """Role patří doméně a je definovaná v jejím modulu."""
    module = getattr(role.check, "__module__", "") or ""
    return role.domain == domain.code and module in {f"olaf_mcp.{m}" for m in domain.modules}


def load_modules(domain: McpDomain) -> None:
    """Načte moduly domény a ověří, že jejich nástroje a role patří jen jí.

    Nástroj jiné domény, se scope jiné domény, zápisový nástroj bez
    zápisového scope vlastní domény nebo role cizí domény zastaví start;
    nástroje a role z modulu se před tím odregistrují.
    """
    from .roles import ROLES
    from .tools import REGISTRY

    before, roles_before = set(REGISTRY), set(ROLES)
    added: list = []
    added_roles: list = []
    try:
        for module in domain.modules:
            importlib.import_module(f"olaf_mcp.{module}")
    finally:
        added = [REGISTRY[name] for name in REGISTRY if name not in before]
        added_roles = [ROLES[code] for code in ROLES if code not in roles_before]
    bad = [tool.name for tool in added if not tool_scope_ok(tool, domain)]
    bad_roles = [role.code for role in added_roles if not role_owned(role, domain)]
    if bad or bad_roles:
        for tool in added:
            REGISTRY.pop(tool.name, None)
        for role in added_roles:
            ROLES.pop(role.code, None)
        if bad:
            raise DomainConfigError(f"MCP domain {domain.code!r} registers tools outside its scopes: {bad}")
        raise DomainConfigError(f"MCP domain {domain.code!r} registers roles of other domains: {bad_roles}")


def verify_registry() -> None:
    """Kontrola celého registru po načtení domén nasazení (fail closed).

    Každý nástroj je buď společný nástroj jádra (jen čtení), nebo patří
    nasazené doméně a používá jen její scope - bez ohledu na to, kdy a
    odkud se zaregistroval.
    """
    from .tools import REGISTRY

    current = {d.code: d for d in configured()}
    bad = []
    for tool in REGISTRY.values():
        if tool.domain == CORE:
            ok = tool.name in CORE_TOOLS and tool.any_domain_read and not tool.is_writing
        else:
            ok = tool.domain in current and tool_scope_ok(tool, current[tool.domain])
        if not ok:
            bad.append(tool.name)
    if bad:
        raise DomainConfigError(f"MCP registry contains tools outside configured domains: {sorted(bad)}")
    # Role: jen nasazené domény a jen z jejich modulů (i když se modul
    # načetl dřív než doména nebo roli zaregistroval cizí modul).
    from .roles import ROLES

    bad_roles = [
        code for code, role in ROLES.items()
        if role.domain not in current or not role_owned(role, current[role.domain])
    ]
    if bad_roles:
        raise DomainConfigError(f"MCP role registry contains roles outside configured domains: {sorted(bad_roles)}")
    for domain in current.values():
        for name in ("skill_content", "enabled"):
            hook = getattr(domain, name)
            if hook and not callable(_hook(hook)):
                raise DomainConfigError(f"MCP domain {domain.code!r} {name} is not callable")


def domain_enabled(code: str | None) -> bool:
    """Je doména nasazená a zapnutá? Chyba vypínače znamená vypnuto."""
    domain = next((d for d in configured() if d.code == code), None)
    if domain is None:
        return False
    if not domain.enabled:
        return True
    try:
        return _hook(domain.enabled)() is True
    except Exception:
        logger.exception("MCP domain enabled check failed (domain=%s)", code)
        return False


def domain_skill_content(code: str | None, skill_code: str, content: str) -> str:
    """Obsah skillu po úpravě jeho domény (jen nasazené domény s háčkem)."""
    domain = next((d for d in configured() if d.code == code), None)
    if domain is None or not domain.skill_content:
        return content
    return _hook(domain.skill_content)(skill_code, content)
