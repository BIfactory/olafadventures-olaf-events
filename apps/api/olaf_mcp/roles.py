"""Registr odvozených rolí pro dostupnost skillů (A6, A7, T6, T7).

Role se nikde neukládají ani nepřidělují. Každá je jen pojmenovaný dotaz
nad existujícími daty aplikace a patří právě jedné doméně MCP. Doména
registruje své role voláním ``register_role`` z modulů uvedených
v ``McpDomain.modules``. Role určuje jen to, které skilly její domény
uživatel uvidí; data v nástrojích se dál autorizují pro každý záznam zvlášť.

Po inicializaci aplikace se registr uzamkne (``seal``). Role domény, která
není v nasazení, se nevyhodnocuje a nic nezpřístupní.

Oprávnění skilly vytvářet, schvalovat a publikovat s rolemi nesouvisí:
je to oprávnění Django adminu, které se přiděluje ručně tvůrcům aplikace.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("olaf_mcp")

ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
DOMAIN_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


@dataclass(frozen=True)
class Role:
    code: str
    label: str
    check: Callable[[Any], bool]
    # Kód domény MCP, které role patří (povinné).
    domain: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not ROLE_CODE_RE.match(self.code):
            raise ValueError(f"Invalid role code {self.code!r}")
        if not isinstance(self.domain, str) or not DOMAIN_CODE_RE.match(self.domain) or self.domain == "core":
            raise ValueError(f"Role {self.code!r} must belong to an MCP domain")
        if not callable(self.check):
            raise ValueError(f"Role {self.code!r} check must be callable")


ROLES: dict[str, Role] = {}
_sealed = False


def seal() -> None:
    """Uzamkne registr po inicializaci aplikace (``OlafMcpConfig.ready``)."""
    global _sealed
    _sealed = True


def register_role(role: Role) -> Role:
    if _sealed:
        raise RuntimeError(f"MCP role registry is sealed; cannot register {getattr(role, 'code', role)!r}")
    if not isinstance(role, Role):
        raise TypeError("Only Role instances can be registered")
    if role.code in ROLES:
        raise ValueError(f"Role {role.code!r} is already registered")
    ROLES[role.code] = role
    return role


def _configured_codes() -> set[str]:
    from . import domains

    return {d.code for d in domains.configured()}


def _active_roles(domain_codes: Iterable[str] | None = None) -> list[Role]:
    """Role nasazených domén (volitelně jen vybraných)."""
    codes = _configured_codes()
    if domain_codes is not None:
        codes &= set(domain_codes)
    return [role for role in ROLES.values() if role.domain in codes]


def known_role_codes(domain: str | None = None) -> set[str]:
    """Kódy rolí nasazených domén; s ``domain`` jen role této domény."""
    return {r.code for r in _active_roles(None if domain is None else [domain])}


def role_domain(code: str) -> str | None:
    role = ROLES.get(code)
    return role.domain if role is not None and role.domain in _configured_codes() else None


def role_choices(domain: str | None = None) -> list[tuple[str, str]]:
    roles = sorted(_active_roles(None if domain is None else [domain]), key=lambda r: (r.domain, r.code))
    multi = len(_configured_codes()) > 1
    return [(r.code, f"{r.domain}: {r.label}" if multi else r.label) for r in roles]


def user_roles(user, domain_codes: Iterable[str] | None = None) -> frozenset[str]:
    """Role uživatele v nasazených a zapnutých doménách (volitelně jen ve vybraných).

    Role vypnuté domény se nevyhodnocují. Chyba při vyhodnocení role
    znamená, že role neplatí.
    """
    from . import domains

    if user is None or not user.is_authenticated or not user.is_active:
        return frozenset()
    enabled = {code for code in _configured_codes() if domains.domain_enabled(code)}
    granted = set()
    for role in _active_roles(enabled if domain_codes is None else enabled & set(domain_codes)):
        try:
            if role.check(user) is True:
                granted.add(role.code)
        except Exception:
            logger.exception("MCP role check failed (role=%s)", role.code)
    return frozenset(granted)
