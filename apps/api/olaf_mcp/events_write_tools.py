"""Zápisové MCP nástroje OLAF Events (etapa E1e, požadavek A5).

Zásady:

* Vyžadují scope ``events:write`` a oprávnění ke konkrétní akci nebo
  komunitě; scope sám nestačí. Pořadatelem je aktivní vlastník/správce
  komunity nebo spolupořadatel akce (stejně jako u čtecích nástrojů).
* Zápis provádí stávající endpoint aplikace (``events_bridge``), včetně
  jeho kontrol, auditu a notifikací. Paralelní obchodní logika nevzniká.
* Změny, které uvidí nebo pocítí jiní lidé (zveřejnění, viditelnost, úpravy
  už zveřejněné akce, sdílení do komunit, zrušení), mají náhled
  a jednorázové potvrzení (``confirmations``).
* Výstupy obsahují jen bezpečný souhrn akce z E1c: žádné osobní údaje
  účastníků, popis ani místo srazu, žádná data ze Stravy.
* Trvalé mazání akcí MCP nenabízí; akci lze jen zrušit.
"""
from __future__ import annotations

import json
import secrets
import zoneinfo

from django.conf import settings
from django.db import transaction

from events import views as event_views
from events.models import RSVP, Event, EventCollaborator
from workspaces import views as workspace_views
from workspaces.models import Workspace, WorkspaceMember

from . import confirmations, events_bridge
from .events_domain import DOMAIN_CODE, WRITE_SCOPE
from .events_tools import (
    EVENT_ID_SCHEMA,
    EVENT_SUMMARY_SCHEMA,
    NOT_FOUND_MESSAGE,
    _event_summary,
    active_managed_workspace_ids,
    can_manage,
    suppress_total,
)
from .tools import Tool, ToolContext, ToolError, ToolPermissionDenied, register

COMMUNITY_NOT_FOUND = "Komunita nenalezena nebo v ní nemůžete vytvářet ani sdílet akce."
DATETIME_SCHEMA = {
    "type": "string",
    "maxLength": 40,
    "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$",
    "description": "Datum a čas ve formátu ISO 8601 s časovou zónou, např. 2027-05-01T09:00:00+02:00.",
}
SLUG_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 100, "pattern": r"^[a-z0-9-]+$"}
TIMEZONE_SCHEMA = {
    "type": "string",
    "maxLength": 50,
    "pattern": r"^[A-Za-z][A-Za-z0-9_+/-]*$",
    "description": "Časové pásmo IANA, např. Europe/Prague.",
}
MAX_BLOCKS = 50
CLOSED_STATUSES = (Event.STATUS_CANCELLED, Event.STATUS_COMPLETED)
SUMMARY = EVENT_SUMMARY_SCHEMA


# --- společné ---------------------------------------------------------------
def managed_event(ctx: ToolContext, event_id: str, *, lock: bool = False) -> Event:
    """Akce, kterou uživatel smí spravovat; jinak stejná chyba jako neexistující.

    S ``lock=True`` (jen uvnitř transakce zápisu) zamkne akci i záznamy, ze
    kterých plyne oprávnění uživatele (členství v komunitě akce, spolupořadatelství).
    Souběžné odebrání oprávnění nebo změna akce tak počká na konec zápisu,
    případně zápis uvidí už nový stav; mezi kontrolou a zápisem nezbývá okno.
    """
    queryset = Event.objects.select_related("workspace")
    event = queryset.filter(public_id=event_id).first()
    if event is not None and lock:
        list(
            WorkspaceMember.objects.select_for_update()
            .filter(user=ctx.user, workspace_id=event.workspace_id)
            .values_list("pk", flat=True)
        )
        list(
            EventCollaborator.objects.select_for_update()
            .filter(user=ctx.user, event_id=event.pk)
            .values_list("pk", flat=True)
        )
        workspace_id = event.workspace_id
        event = queryset.select_for_update(of=("self",)).filter(pk=event.pk).first()
        if event is not None and event.workspace_id != workspace_id:
            # Akce se mezitím přesunula: zamčené oprávnění patří jiné komunitě.
            raise ToolError("Akce se právě změnila. Zopakujte požadavek.", code="invalid_state")
    if event is None or not can_manage(ctx.user, event):
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    return event


def event_state(event: Event) -> dict:
    """Otisk stavu akce pro potvrzení: jakákoli změna akce ho změní."""
    return {
        "id": event.pk,
        "status": event.status,
        "visibility": event.visibility,
        "workspace": event.workspace_id,
        "updated_at": event.updated_at.isoformat() if event.updated_at else None,
        "shared": sorted(event.shared_workspaces.values_list("pk", flat=True)),
        # Změna přihlášek mění dopad zrušení i úprav (počet dotčených).
        "registrations": sorted(
            RSVP.objects.filter(event=event).values_list("pk", "status")
        ),
    }


def summary(event: Event) -> dict:
    return _event_summary(event, ["organizer"])


def notified_communities(event: Event) -> list[str]:
    """Komunity, jejichž členové mohou dostat upozornění při zveřejnění."""
    names = [] if event.workspace.is_personal else [event.workspace.name]
    return names + sorted(event.shared_workspaces.values_list("name", flat=True))


def share_link(event: Event) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/e/{event.public_id}"


def run_view(ctx: ToolContext, view, method: str, data: dict | None = None, **kwargs):
    if not ctx.http_host or not ctx.client_id:
        # Bez ověřeného hostu a klienta nelze zápis provést ani vázat potvrzení.
        raise ToolError("Zápis není z tohoto připojení dostupný.", code="unavailable")
    result = events_bridge.call(ctx, view, method, data, **kwargs)
    if result.status in (401, 403, 404):
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    if not result.ok:
        raise ToolError(events_bridge.error_text(result), code="rejected_by_app")
    return result


def preview_response(ctx: ToolContext, arguments: dict, event: Event, preview: dict) -> dict:
    tool = REGISTRY_TITLES.get(ctx.tool_name, ctx.tool_name)
    body = {"event": summary(event), "preview": preview}
    issued = confirmations.issue(ctx, arguments, event_state(event), title=tool, preview=body)
    return {
        "status": "preview",
        **body,
        **issued,
        "instructions": (
            "Nic nebylo změněno. Změnu musí schválit sám uživatel v OLAF: předejte mu "
            "odkaz approval_url. Až ji tam schválí, zavolejte nástroj znovu se stejnými "
            "argumenty a s parametrem confirmation."
        ),
    }


def confirm_and_execute(ctx: ToolContext, arguments: dict, event_id: str, execute) -> Event:
    """Provede schválenou změnu v jedné transakci.

    Pod zámky (akce, oprávnění) ověří oprávnění, porovná stav s náhledem,
    spotřebuje potvrzení a zavolá endpoint aplikace. Pokud cokoli selže,
    nic se neuloží. E-maily a upozornění endpoint rozesílá až po uložení
    (transaction.on_commit), tedy po uvolnění zámků.
    """
    try:
        with transaction.atomic():
            event = managed_event(ctx, event_id, lock=True)
            confirmations.consume(ctx, arguments, event_state(event))
            execute(event)
    except confirmations.StaleConfirmation:
        confirmations.invalidate(ctx, arguments)
        ctx.notes["audit_detail"] = "confirmation_stale"
        raise ToolError(confirmations.STALE_MESSAGE, code="confirmation_stale") from None
    return Event.objects.select_related("workspace").get(pk=event.pk)


def execute_draft_edit(ctx: ToolContext, event_id: str, execute) -> Event:
    """Úprava konceptu bez potvrzení; pod zámkem ověří, že je akce stále konceptem.

    Koncept nemá účastníky ani upozornění, zápis proto smí běžet pod zámkem
    (souběžné úpravy se neztratí).
    """
    with transaction.atomic():
        locked = managed_event(ctx, event_id, lock=True)
        if locked.status != Event.STATUS_DRAFT:
            raise ToolError(
                "Akce mezitím přestala být konceptem. Zopakujte požadavek; vrátí náhled.",
                code="invalid_state",
            )
        execute(locked)
    return Event.objects.select_related("workspace").get(pk=locked.pk)


def executed(event: Event, **extra) -> dict:
    return {"status": "done", "event": summary(event), **extra}


def _check_timezone(value: str | None) -> None:
    if value is None:
        return
    try:
        zoneinfo.ZoneInfo(value)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as exc:
        raise ToolError("Neznámé časové pásmo.", code="input_invalid") from exc


PREVIEW_OUTPUT = {
    "status": {"type": "string", "enum": ["preview", "done"]},
    "event": SUMMARY,
    "preview": {"type": "object"},
    "confirmation": {"type": "string"},
    "confirmation_expires_at": {"type": "string"},
    "approval_url": {"type": "string"},
    "instructions": {"type": "string"},
}


# --- create_event -----------------------------------------------------------
def _create_event(ctx: ToolContext, args: dict) -> dict:
    """Jednoduchá tvorba akce (B7) přes stejnou službu jako webový formulář."""
    _check_timezone(args.get("timezone"))
    community = args.get("community")
    if community:
        workspace = Workspace.objects.filter(slug=community, is_personal=False).first()
        if workspace is None or workspace.pk not in active_managed_workspace_ids(ctx.user):
            raise ToolPermissionDenied(COMMUNITY_NOT_FOUND)
    else:
        result = run_view(ctx, workspace_views.my_personal_workspace, "get")
        workspace = Workspace.objects.get(slug=result.data["slug"], is_personal=True)
    # Vždy koncept: zveřejnění je samostatný krok s potvrzením uživatelem.
    payload = {"title": args["title"], "starts_at": args["starts_at"], "publish": False}
    for source, target in (("ends_at", "ends_at"), ("timezone", "tz"),
                           ("location", "location_text"), ("map_url", "map_url"),
                           ("description", "description")):
        if source in args:
            payload[target] = args[source]
    result = run_view(
        ctx, event_views.create_simple_event, "post", payload, workspace_slug=workspace.slug
    )
    event = Event.objects.select_related("workspace").get(public_id=result.data["public_id"])
    return {
        "status": "done",
        "event": summary(event),
        "note": (
            "Akce je uložená jako koncept se základní stránkou (popis, trasa); vidí ji jen "
            "pořadatelé. Zveřejnění: update_event s publish=true. Další sekce: add_section."
        ),
    }


CREATE_EVENT = register(
    Tool(
        name="create_event",
        title="Vytvořit akci",
        description=(
            "Vytvoří novou akci jako koncept (neveřejný) v osobním prostoru uživatele, "
            "nebo v komunitě, kterou uživatel spravuje. Zveřejnění je samostatný krok "
            "s potvrzením (update_event s publish=true)."
        ),
        required_scope=WRITE_SCOPE,
        domain=DOMAIN_CODE,
        handler=_create_event,
        is_writing=True,
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "starts_at": DATETIME_SCHEMA,
                "ends_at": {**DATETIME_SCHEMA, "description": "Nepovinné; jinak 3 hodiny od začátku."},
                "timezone": TIMEZONE_SCHEMA,
                "location": {"type": "string", "maxLength": 300},
                "map_url": {
                    "type": "string",
                    "maxLength": 500,
                    "pattern": "^https?://",
                    "description": "Odkaz na trasu nebo mapu (např. Mapy.cz).",
                },
                "description": {"type": "string", "maxLength": 10000, "description": "Krátký popis."},
                "community": {
                    **SLUG_SCHEMA,
                    "description": "Slug komunity (list_communities); bez něj osobní prostor.",
                },
            },
            "required": ["title", "starts_at"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "event": SUMMARY,
                "note": {"type": "string"},
            },
            "required": ["status", "event"],
            "additionalProperties": False,
        },
    )
)


# --- update_event -----------------------------------------------------------
UPDATE_FIELDS = {
    "title": "title",
    "description": "description",
    "starts_at": "starts_at",
    "ends_at": "ends_at",
    "timezone": "tz",
    "location": "location_text",
    "meeting_point": "meeting_point_text",
    "capacity": "capacity",
    "waitlist_enabled": "waitlist_enabled",
    "requires_approval": "requires_approval",
    "registration_opens_at": "registration_opens_at",
    "registration_closes_at": "registration_closes_at",
    "difficulty": "difficulty",
    "visibility": "visibility",
}


def _update_payload(event: Event, args: dict) -> dict:
    payload = {target: args[source] for source, target in UPDATE_FIELDS.items() if source in args}
    if args.get("publish"):
        payload["status"] = Event.STATUS_PUBLISHED
    return payload


def _update_event(ctx: ToolContext, args: dict) -> dict:
    event = managed_event(ctx, args["event_id"])
    _check_timezone(args.get("timezone"))
    if event.status in CLOSED_STATUSES:
        raise ToolError("Zrušenou nebo ukončenou akci nelze přes MCP upravovat.", code="invalid_state")
    if args.get("publish") is False:
        raise ToolError("Parametr publish přijímá jen true.", code="input_invalid")
    if args.get("publish") and event.status != Event.STATUS_DRAFT:
        raise ToolError("Akce už je zveřejněná.", code="invalid_state")
    payload = _update_payload(event, args)
    if not payload:
        raise ToolError("Zadejte alespoň jednu změnu.", code="input_invalid")
    sensitive = (
        event.status != Event.STATUS_DRAFT or "visibility" in payload or "status" in payload
    )

    def execute(locked: Event) -> None:
        run_view(
            ctx, event_views.update_event, "patch", payload,
            workspace_slug=locked.workspace.slug, event_slug=locked.slug,
        )

    if not sensitive:
        return executed(execute_draft_edit(ctx, args["event_id"], execute))

    if confirmations.CONFIRMATION_FIELD not in args:
        effects = []
        if "status" in payload:
            effects.append(
                "Akce se zveřejní: kdokoli s odkazem ji uvidí."
                if payload.get("visibility", event.visibility) == Event.VISIBILITY_PUBLIC
                else "Akce se zveřejní pro pozvané (viditelnost: jen pozvaní)."
            )
            notified = notified_communities(event)
            if notified:
                effects.append(
                    "Členové těchto komunit mohou dostat upozornění na novou akci: "
                    + ", ".join(notified) + "."
                )
        if "visibility" in payload:
            effects.append(f"Viditelnost se změní z {event.visibility} na {payload['visibility']}.")
        if event.status != Event.STATUS_DRAFT:
            effects.append("Přihlášení účastníci mohou dostat upozornění o změně.")
        changes = [
            {"field": source, "new_value": args[source]}
            for source in UPDATE_FIELDS if source in args
        ] + ([{"field": "status", "new_value": Event.STATUS_PUBLISHED}] if args.get("publish") else [])
        return preview_response(ctx, args, event, {"changes": changes, "effects": effects})

    updated = confirm_and_execute(ctx, args, args["event_id"], execute)
    return executed(updated)


UPDATE_EVENT = register(
    Tool(
        name="update_event",
        title="Upravit akci",
        description=(
            "Upraví akci, kterou uživatel pořádá. Úprava konceptu se provede hned. "
            "Zveřejnění (publish), změna viditelnosti a úpravy už zveřejněné akce "
            "vyžadují náhled a potvrzení: první volání vrátí náhled a kód confirmation, "
            "který po souhlasu uživatele pošlete ve druhém volání se stejnými argumenty."
        ),
        required_scope=WRITE_SCOPE,
        domain=DOMAIN_CODE,
        handler=_update_event,
        is_writing=True,
        input_schema={
            "type": "object",
            "properties": {
                "event_id": EVENT_ID_SCHEMA,
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "description": {"type": "string", "maxLength": 10000},
                "starts_at": DATETIME_SCHEMA,
                "ends_at": DATETIME_SCHEMA,
                "timezone": TIMEZONE_SCHEMA,
                "location": {"type": "string", "maxLength": 300},
                "meeting_point": {"type": "string", "maxLength": 300},
                "capacity": {"type": ["integer", "null"], "minimum": 0, "maximum": 100000},
                "waitlist_enabled": {"type": "boolean"},
                "requires_approval": {"type": "boolean"},
                "registration_opens_at": {**DATETIME_SCHEMA, "type": ["string", "null"]},
                "registration_closes_at": {**DATETIME_SCHEMA, "type": ["string", "null"]},
                "difficulty": {
                    "type": "string",
                    "enum": [""] + [key for key, _label in Event.DIFFICULTY_CHOICES],
                },
                "visibility": {
                    "type": "string",
                    "enum": [Event.VISIBILITY_PUBLIC, Event.VISIBILITY_INVITE_ONLY],
                },
                "publish": {"type": "boolean", "description": "true = zveřejnit koncept."},
                "confirmation": confirmations.CONFIRMATION_SCHEMA,
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": PREVIEW_OUTPUT,
            "required": ["status", "event"],
            "additionalProperties": False,
        },
    )
)


# --- add_section ------------------------------------------------------------
TEXT = {"type": "string", "maxLength": 300}
LONG_TEXT = {"type": "string", "maxLength": 5000}
SECTION_FIELDS = {
    "prose": {"eyebrow", "heading", "body"},
    "faq": {"eyebrow", "title", "items"},
    "practical": {
        "eyebrow", "title", "transport", "accommodation", "gear", "difficulty_note",
        "difficulty_level",
    },
    "map": {"eyebrow", "title", "caption", "map_url"},
}


def _add_section(ctx: ToolContext, args: dict) -> dict:
    event = managed_event(ctx, args["event_id"])
    if event.status in CLOSED_STATUSES:
        raise ToolError("Zrušenou nebo ukončenou akci nelze přes MCP upravovat.", code="invalid_state")
    section_type = args["section_type"]
    content = args.get("content") or {}
    unexpected = sorted(set(content) - SECTION_FIELDS[section_type])
    if unexpected:
        raise ToolError(
            f"Pole {', '.join(unexpected)} nepatří k sekci typu {section_type}.",
            code="input_invalid",
        )
    if len(event.blocks or []) >= MAX_BLOCKS:
        raise ToolError(f"Akce už má {MAX_BLOCKS} sekcí.", code="invalid_state")
    block = {"id": f"mcp-{secrets.token_hex(6)}", "type": section_type, "payload": dict(content)}

    def execute(locked: Event) -> None:
        # Pod zámkem akce: sekce se připojí k aktuálnímu seznamu (bez ztráty souběžné změny).
        run_view(
            ctx, event_views.update_event, "patch", {"blocks": [*(locked.blocks or []), block]},
            workspace_slug=locked.workspace.slug, event_slug=locked.slug,
        )

    if event.status == Event.STATUS_DRAFT:
        return executed(execute_draft_edit(ctx, args["event_id"], execute), section_id=block["id"])

    if confirmations.CONFIRMATION_FIELD not in args:
        preview = {
            "section_type": section_type,
            "content": content,
            "content_text": json.dumps(content, ensure_ascii=False, indent=2),
            "effects": ["Sekce se přidá na zveřejněnou stránku akce."],
        }
        return preview_response(ctx, args, event, preview)
    updated = confirm_and_execute(ctx, args, args["event_id"], execute)
    return executed(updated, section_id=block["id"])


ADD_SECTION = register(
    Tool(
        name="add_section",
        title="Přidat sekci akce",
        description=(
            "Přidá na konec stránky akce sekci typu prose (text), faq, practical "
            "(praktické informace) nebo map (odkaz na trasu). U zveřejněné akce "
            "vyžaduje náhled a potvrzení."
        ),
        required_scope=WRITE_SCOPE,
        domain=DOMAIN_CODE,
        handler=_add_section,
        is_writing=True,
        input_schema={
            "type": "object",
            "properties": {
                "event_id": EVENT_ID_SCHEMA,
                "section_type": {"type": "string", "enum": sorted(SECTION_FIELDS)},
                "content": {
                    "type": "object",
                    "properties": {
                        "eyebrow": {"type": "string", "maxLength": 100},
                        "heading": TEXT,
                        "title": TEXT,
                        "body": LONG_TEXT,
                        "caption": {"type": "string", "maxLength": 500},
                        "map_url": {"type": "string", "maxLength": 2000, "pattern": "^https://"},
                        "transport": LONG_TEXT,
                        "accommodation": LONG_TEXT,
                        "gear": LONG_TEXT,
                        "difficulty_note": LONG_TEXT,
                        "difficulty_level": {"type": "integer", "minimum": 0, "maximum": 5},
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 30,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "question": {"type": "string", "minLength": 1, "maxLength": 300},
                                    "answer": {"type": "string", "minLength": 1, "maxLength": 2000},
                                },
                                "required": ["question", "answer"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "additionalProperties": False,
                },
                "confirmation": confirmations.CONFIRMATION_SCHEMA,
            },
            "required": ["event_id", "section_type", "content"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {**PREVIEW_OUTPUT, "section_id": {"type": "string"}},
            "required": ["status", "event"],
            "additionalProperties": False,
        },
    )
)


# --- share_event ------------------------------------------------------------
def shareable_workspace_ids(user) -> set[int]:
    """Komunity, do kterých smí uživatel sdílet: aktivní členství a právo sdílet."""
    memberships = WorkspaceMember.objects.filter(
        user=user, status=WorkspaceMember.STATUS_ACTIVE, workspace__is_personal=False
    ).select_related("workspace")
    return {
        m.workspace_id
        for m in memberships
        if m.role in (WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN)
        or m.workspace.event_sharing_policy == Workspace.EVENT_SHARING_MEMBERS
    }


def link_shareable(event: Event) -> bool:
    """Odkaz pro kohokoli jen u zveřejněné akce s viditelností „kdokoli s odkazem“."""
    return event.status == Event.STATUS_PUBLISHED and event.visibility == Event.VISIBILITY_PUBLIC


def _share_output(event: Event, status: str = "done", **extra) -> dict:
    published = link_shareable(event)
    return {
        "status": status,
        "event": summary(event),
        "share_link": share_link(event) if published else None,
        "shared_communities": sorted(event.shared_workspaces.values_list("name", flat=True)),
        **extra,
    }


def _share_event(ctx: ToolContext, args: dict) -> dict:
    event = managed_event(ctx, args["event_id"])
    requested = args.get("communities") or []
    if not requested:
        ctx.notes["audit_detail"] = "link"
        if event.status != Event.STATUS_PUBLISHED:
            raise ToolError(
                "Odkaz ke sdílení je dostupný až u zveřejněné akce (update_event s publish=true).",
                code="invalid_state",
            )
        if event.visibility != Event.VISIBILITY_PUBLIC:
            raise ToolError(
                "Akce je jen pro pozvané; odkaz pro kohokoli MCP nevydává.",
                code="invalid_state",
            )
        return _share_output(event)

    if event.status in CLOSED_STATUSES:
        raise ToolError("Zrušenou nebo ukončenou akci nelze sdílet.", code="invalid_state")
    allowed = shareable_workspace_ids(ctx.user)
    targets = list(Workspace.objects.filter(slug__in=requested, is_personal=False))
    if len(targets) != len(set(requested)) or any(
        ws.pk not in allowed or ws.pk == event.workspace_id for ws in targets
    ):
        raise ToolPermissionDenied(COMMUNITY_NOT_FOUND)
    current = list(event.shared_workspaces.all())
    if any(ws.pk not in allowed for ws in current):
        # Stávající sdílení by aplikace při přepisu seznamu odebrala.
        raise ToolError(
            "Sdílení této akce zahrnuje komunity, které nespravujete. Upravte ho v aplikaci.",
            code="invalid_state",
        )
    new = [ws for ws in targets if ws.pk not in {c.pk for c in current}]
    if not new:
        raise ToolError("Akce už je do zadaných komunit sdílená.", code="invalid_state")

    def execute(locked: Event) -> None:
        # Práva ke sdílení se ověří znovu pod zámkem (mohla se změnit).
        target_ids = [ws.pk for ws in new]
        list(Workspace.objects.select_for_update().filter(pk__in=target_ids).values_list("pk", flat=True))
        list(
            WorkspaceMember.objects.select_for_update()
            .filter(user=ctx.user, workspace_id__in=target_ids)
            .values_list("pk", flat=True)
        )
        allowed_now = shareable_workspace_ids(ctx.user)
        if any(ws.pk not in allowed_now for ws in [*new, *locked.shared_workspaces.all()]):
            raise ToolPermissionDenied(COMMUNITY_NOT_FOUND)
        slugs = sorted({ws.slug for ws in locked.shared_workspaces.all()} | {ws.slug for ws in new})
        run_view(
            ctx, event_views.update_event, "patch", {"shared_workspace_slugs": slugs},
            workspace_slug=locked.workspace.slug, event_slug=locked.slug,
        )

    if confirmations.CONFIRMATION_FIELD not in args:
        effects = ["Členové uvedených komunit uvidí akci ve svých přehledech."]
        if event.status == Event.STATUS_PUBLISHED:
            effects.append("Členové mohou dostat upozornění na novou akci.")
        response = preview_response(
            ctx, args, event,
            {"add_communities": sorted(ws.name for ws in new), "effects": effects},
        )
        return response
    updated = confirm_and_execute(ctx, args, args["event_id"], execute)
    return _share_output(updated)


SHARE_EVENT = register(
    Tool(
        name="share_event",
        title="Sdílet akci",
        description=(
            "Bez parametru communities vrátí odkaz ke sdílení zveřejněné akce. "
            "S communities akci nasdílí do dalších komunit, kde uživatel smí sdílet "
            "(vyžaduje náhled a potvrzení). Přidávání dalších osob jako spolupořadatelů "
            "MCP zatím nenabízí."
        ),
        required_scope=WRITE_SCOPE,
        domain=DOMAIN_CODE,
        handler=_share_event,
        is_writing=True,
        input_schema={
            "type": "object",
            "properties": {
                "event_id": EVENT_ID_SCHEMA,
                "communities": {
                    "type": "array",
                    "maxItems": 10,
                    "uniqueItems": True,
                    "items": SLUG_SCHEMA,
                    "description": "Slugy komunit (list_communities), do kterých akci sdílet.",
                },
                "confirmation": confirmations.CONFIRMATION_SCHEMA,
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                **PREVIEW_OUTPUT,
                "share_link": {"type": ["string", "null"]},
                "shared_communities": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["status", "event"],
            "additionalProperties": False,
        },
    )
)


# --- cancel_event -----------------------------------------------------------
def _cancel_event(ctx: ToolContext, args: dict) -> dict:
    event = managed_event(ctx, args["event_id"])
    if event.status in CLOSED_STATUSES:
        raise ToolError("Akce už je zrušená nebo ukončená.", code="invalid_state")

    def execute(locked: Event) -> None:
        run_view(
            ctx, event_views.cancel_event, "post", {"reason": args.get("reason", "")},
            workspace_slug=locked.workspace.slug, event_slug=locked.slug,
        )

    if confirmations.CONFIRMATION_FIELD not in args:
        affected = (
            RSVP.objects.filter(event=event)
            .exclude(status__in=[RSVP.STATUS_NO, RSVP.STATUS_CANCELLED])
            .count()
        )
        preview = {
            "affected_registrations": suppress_total(affected),
            "effects": [
                "Akce se označí jako zrušená; nesmaže se.",
                "Přihlášení dostanou e-mail o zrušení (s uvedeným důvodem).",
                "Zrušení nelze přes MCP vrátit.",
            ],
            "reason": args.get("reason", ""),
        }
        return preview_response(ctx, args, event, preview)
    updated = confirm_and_execute(ctx, args, args["event_id"], execute)
    return executed(updated)


CANCEL_EVENT = register(
    Tool(
        name="cancel_event",
        title="Zrušit akci",
        description=(
            "Zruší akci, kterou uživatel pořádá (nesmaže ji). Přihlášení dostanou e-mail. "
            "Vždy vyžaduje náhled a potvrzení."
        ),
        required_scope=WRITE_SCOPE,
        domain=DOMAIN_CODE,
        handler=_cancel_event,
        is_writing=True,
        destructive=True,
        input_schema={
            "type": "object",
            "properties": {
                "event_id": EVENT_ID_SCHEMA,
                "reason": {"type": "string", "maxLength": 500},
                "confirmation": confirmations.CONFIRMATION_SCHEMA,
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": PREVIEW_OUTPUT,
            "required": ["status", "event"],
            "additionalProperties": False,
        },
    )
)


REGISTRY_TITLES = {
    tool.name: tool.title
    for tool in (CREATE_EVENT, UPDATE_EVENT, ADD_SECTION, SHARE_EVENT, CANCEL_EVENT)
}
