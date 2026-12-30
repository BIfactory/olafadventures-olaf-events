"""Skilly: dostupnost podle rolí, publikování, návrat a doručení přes MCP.

* Uživatel dostane jen aktuálně publikovanou verzi aktivního skillu, pokud
  je verze určená všem přihlášeným, nebo některé z jeho odvozených rolí.
  Koncepty a starší verze se přes MCP nikdy nevydávají; nedostupný skill
  se chová stejně jako neexistující.
* Skilly vytvářejí, schvalují a publikují jen tvůrci aplikace přes Django
  admin (oprávnění ``olaf_mcp.publish_skillversion``). Obsah se čte
  z databáze při každém požadavku, změna proto nevyžaduje nasazení.
* Společný základ pro OLAF Events i OLAF Training: aplikace dodá jen své
  role (``roles.register_role``) a scope.
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import F, Max
from django.utils import timezone

from . import domains
from .models import Skill, SkillChange, SkillVersion
from .roles import role_domain, user_roles
from .tools import READ_SCOPE, Tool, ToolContext, ToolError, register

SKILL_SCOPE = READ_SCOPE
NOT_FOUND_MESSAGE = "Skill nenalezen nebo k němu nemáte přístup."
CODE_SCHEMA = {
    "type": "string",
    "minLength": 1,
    "maxLength": 64,
    "pattern": r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    "description": "Kód skillu (pole code z list_skills).",
}


class SkillError(Exception):
    """Neplatná operace se skillem (zobrazí se tvůrci v adminu)."""


# --- dostupnost --------------------------------------------------------------
def available_versions(user, scopes) -> list[SkillVersion]:
    """Aktuálně publikované verze skillů dostupné uživateli, seřazené podle kódu.

    Skill domény jen s čtecím scope té domény a jen při zapnuté doméně.
    Skill určený rolím dostane jen uživatel s rolí téže domény; neznámá
    nebo cizí role v uložené verzi nic nezpřístupní (fail closed).
    """
    readable = {code for code in domains.readable_codes(scopes) if domains.domain_enabled(code)}
    if not readable:
        return []
    roles = user_roles(user, readable)
    versions = (
        SkillVersion.objects.filter(
            skill__is_active=True,
            skill__published_version=F("pk"),
            status=SkillVersion.Status.PUBLISHED,
        )
        .select_related("skill")
        .order_by("skill__code")
    )
    result = []
    for v in versions:
        domain = domains.skill_domain(v.skill.domain)
        if domain not in readable:
            continue
        if v.for_all_users or any(r in roles and role_domain(r) == domain for r in (v.roles or [])):
            result.append(v)
    return result


def get_available(user, scopes, code) -> SkillVersion | None:
    if not isinstance(code, str):
        return None
    for version in available_versions(user, scopes):
        if version.skill.code == code:
            return version
    return None


# --- správa (admin) ----------------------------------------------------------
def log_change(action, skill_code, *, actor=None, version=None, previous=None, detail=""):
    SkillChange.objects.create(
        action=action,
        skill_code=skill_code,
        version_number=version,
        previous_version_number=previous,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        detail=detail[:200],
    )


def next_version_number(skill: Skill) -> int:
    return (skill.versions.aggregate(m=Max("number"))["m"] or 0) + 1


@transaction.atomic
def create_draft(skill: Skill, actor, *, source: SkillVersion | None = None, **fields) -> SkillVersion:
    """Nový koncept; ze zdrojové verze převezme obsah a role."""
    Skill.objects.select_for_update().get(pk=skill.pk)
    if source is not None:
        fields = {
            "title": source.title,
            "description": source.description,
            "content": source.content,
            "roles": list(source.roles),
            "for_all_users": source.for_all_users,
            **fields,
        }
    version = SkillVersion(skill=skill, number=next_version_number(skill), created_by=actor, **fields)
    version.full_clean()
    version.save()
    detail = f"z verze {source.number}" if source is not None else ""
    log_change(
        SkillChange.Action.VERSION_CREATED, skill.code, actor=actor, version=version.number,
        detail=detail,
    )
    return version


@transaction.atomic
def publish(version: SkillVersion, actor, *, approved_fingerprint: str | None = None) -> SkillVersion:
    """Schválení a publikace konceptu.

    ``approved_fingerprint`` je otisk obsahu, který schvalovatel viděl; pokud
    se koncept mezitím změnil, publikace se odmítne (admin ho vždy předává).
    """
    version = SkillVersion.objects.select_for_update().get(pk=version.pk)
    skill = Skill.objects.select_for_update().get(pk=version.skill_id)
    if version.status != SkillVersion.Status.DRAFT:
        raise SkillError("Publikovat lze jen koncept.")
    if approved_fingerprint is not None and approved_fingerprint != version.fingerprint():
        raise SkillError("Koncept byl od kontroly změněn. Zkontrolujte ho znovu.")
    if not version.for_all_users and not version.roles:
        raise SkillError("Před publikováním vyberte role, nebo zvolte dostupnost pro všechny.")
    version.full_clean()
    previous = skill.published_version.number if skill.published_version_id else None
    version.status = SkillVersion.Status.PUBLISHED
    version.published_at = timezone.now()
    version.published_by = actor
    version.save()
    skill.published_version = version
    skill.save(update_fields=["published_version", "updated_at"])
    log_change(
        SkillChange.Action.VERSION_PUBLISHED, skill.code, actor=actor,
        version=version.number, previous=previous,
    )
    return version


@transaction.atomic
def rollback(version: SkillVersion, actor) -> SkillVersion:
    """Aktuální verzí se znovu stane dříve publikovaná verze."""
    version = SkillVersion.objects.select_for_update().get(pk=version.pk)
    skill = Skill.objects.select_for_update().get(pk=version.skill_id)
    if version.status != SkillVersion.Status.PUBLISHED:
        raise SkillError("Vrátit lze jen na dříve publikovanou verzi.")
    if skill.published_version_id == version.pk:
        raise SkillError("Tato verze už je aktuální.")
    previous = skill.published_version.number if skill.published_version_id else None
    skill.published_version = version
    skill.save(update_fields=["published_version", "updated_at"])
    log_change(
        SkillChange.Action.VERSION_ROLLED_BACK, skill.code, actor=actor,
        version=version.number, previous=previous,
    )
    return version


# --- doručení přes MCP (prompts/* a nástroje) --------------------------------
def prompt_descriptor(version: SkillVersion) -> dict:
    return {
        "name": version.skill.code,
        "title": version.title,
        "description": version.description,
        "arguments": [],
    }


def delivered_content(version: SkillVersion) -> str:
    """Obsah k doručení po úpravě domény skillu (Events: upozornění C5
    u skillů AI horského průvodce)."""
    code = domains.skill_domain(version.skill.domain)
    return domains.domain_skill_content(code, version.skill.code, version.content)


def prompt_result(version: SkillVersion) -> dict:
    return {
        "description": version.description,
        "messages": [{"role": "user", "content": {"type": "text", "text": delivered_content(version)}}],
    }


def _summary(version: SkillVersion) -> dict:
    return {
        "code": version.skill.code,
        "title": version.title,
        "description": version.description,
        "version": version.number,
        "published_at": version.published_at.isoformat() if version.published_at else None,
    }


SUMMARY_PROPERTIES = {
    "code": {"type": "string"},
    "title": {"type": "string"},
    "description": {"type": "string"},
    "version": {"type": "integer"},
    "published_at": {"type": ["string", "null"]},
}


def _list_skills(ctx: ToolContext, args: dict) -> dict:
    page, next_cursor = ctx.paginate(available_versions(ctx.user, ctx.scopes))
    return {"skills": [_summary(v) for v in page], "nextCursor": next_cursor}


def _get_skill(ctx: ToolContext, args: dict) -> dict:
    version = get_available(ctx.user, ctx.scopes, args["code"])
    if version is None:
        raise ToolError(NOT_FOUND_MESSAGE, code="permission_denied")
    return {**_summary(version), "content": delivered_content(version)}


LIST_SKILLS = register(
    Tool(
        name="list_skills",
        title="Dostupné skilly",
        description=(
            "Seznam skillů (návodů pro AI), které má uživatel podle své role k dispozici. "
            "Stejné skilly jsou dostupné i jako MCP prompty."
        ),
        required_scope=SKILL_SCOPE,
        domain=domains.CORE,
        any_domain_read=True,
        handler=_list_skills,
        paginated=True,
        output_schema={
            "type": "object",
            "properties": {
                "skills": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": SUMMARY_PROPERTIES,
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["skills"],
            "additionalProperties": False,
        },
    )
)

GET_SKILL = register(
    Tool(
        name="get_skill",
        title="Obsah skillu",
        description="Aktuální publikovaná verze skillu včetně obsahu (pro klienty bez podpory promptů).",
        required_scope=SKILL_SCOPE,
        domain=domains.CORE,
        any_domain_read=True,
        handler=_get_skill,
        max_output_bytes=256 * 1024,
        input_schema={
            "type": "object",
            "properties": {"code": CODE_SCHEMA},
            "required": ["code"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {**SUMMARY_PROPERTIES, "content": {"type": "string"}},
            "required": ["code", "title", "version", "content"],
            "additionalProperties": False,
        },
    )
)
