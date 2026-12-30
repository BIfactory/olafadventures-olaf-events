"""Čtecí MCP nástroje OLAF Events (etapa E1c, požadavek A4).

Zásady:

* Každý přístup ke konkrétní akci se autorizuje. Akce, ke které uživatel
  nemá vztah, se chová stejně jako neexistující (bez prozrazení existence).
* MCP nikdy nedává širší přístup než aplikace. Pořadatelem je vlastník nebo
  správce komunity s aktivním členstvím, nebo spolupořadatel akce.
* Údaje o přihláškách jdou k externímu AI klientovi jen jako agregace
  s potlačením malých skupin: žádné jednotlivé přihlášky, jména, e-maily,
  telefony, odpovědi z dotazníku, dokumenty, smlouvy, faktury ani interní ID.
* Dlouhé volné texty (popis, místo srazu) se dočasně nevydávají; v krátkých
  (název, místo, komunita) se skrývají e-maily a telefonní čísla.
* Data ze Stravy Events nemá a MCP je nevydává.
"""
from __future__ import annotations

import re

from django.db.models import Q
from django.utils import timezone

from events.models import RSVP, Event, EventCollaborator
from events.permissions import can_manage_event
from workspaces.models import WorkspaceMember

from .events_domain import DOMAIN_CODE, READ_SCOPE
from .tools import Tool, ToolContext, ToolPermissionDenied, register

NOT_FOUND_MESSAGE = "Akce nenalezena nebo k ní nemáte přístup."

EVENT_ID_SCHEMA = {
    "type": "string",
    "minLength": 4,
    "maxLength": 32,
    "pattern": "^[a-z0-9]+$",
    "description": "Identifikátor akce (pole id z list_events).",
}
NULLABLE_STRING = {"type": ["string", "null"]}
ROLE_VALUES = ["organizer", "participant"]


# --- přístupová pravidla ---------------------------------------------------
def active_managed_workspace_ids(user) -> set[int]:
    """Komunity, kde je uživatel vlastník nebo správce s AKTIVNÍM členstvím."""
    return set(
        WorkspaceMember.objects.filter(
            user=user,
            status=WorkspaceMember.STATUS_ACTIVE,
            role__in=[WorkspaceMember.ROLE_OWNER, WorkspaceMember.ROLE_ADMIN],
            workspace__is_personal=False,
        ).values_list("workspace_id", flat=True)
    ) | set(
        # Osobní prostor vlastníka (akce bez komunity) - jen role owner.
        WorkspaceMember.objects.filter(
            user=user,
            status=WorkspaceMember.STATUS_ACTIVE,
            role=WorkspaceMember.ROLE_OWNER,
            workspace__is_personal=True,
        ).values_list("workspace_id", flat=True)
    )


def can_manage(user, event: Event) -> bool:
    """Správa akce přes MCP: kontrola aplikace a zároveň aktivní vazba
    (aktivní vlastník/správce komunity, nebo spolupořadatel akce)."""
    if not can_manage_event(user, event):
        return False
    if event.workspace_id in active_managed_workspace_ids(user):
        return True
    return EventCollaborator.objects.filter(event=event, user=user).exists()


def own_rsvp(user, event: Event) -> RSVP | None:
    return (
        RSVP.objects.filter(event=event, user=user)
        .exclude(status=RSVP.STATUS_CANCELLED)
        .first()
    )


def load_event(ctx: ToolContext, event_id: str) -> tuple[Event, bool, RSVP | None]:
    """Akce, ke které má uživatel přístup: (akce, je_správce, vlastní RSVP)."""
    event = Event.objects.select_related("workspace").filter(public_id=event_id).first()
    if event is None:
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    manager = can_manage(ctx.user, event)
    rsvp = own_rsvp(ctx.user, event)
    if not manager and rsvp is None:
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    if not manager and event.status == Event.STATUS_DRAFT:
        # Aplikace ukazuje nepořadateli u konceptu jen náhled; MCP nic.
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    return event, manager, rsvp


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _event_summary(event: Event, roles: list[str]) -> dict:
    return {
        "id": event.public_id,
        "title": safe_text(event.title),
        "starts_at": _iso(event.starts_at),
        "ends_at": _iso(event.ends_at),
        "timezone": event.tz,
        "status": event.status,
        "visibility": event.visibility,
        "location": safe_text(event.location_text),
        "community": None if event.workspace.is_personal else safe_text(event.workspace.name),
        "my_roles": roles,
    }


# --- list_events -----------------------------------------------------------
def _list_events(ctx: ToolContext, args: dict) -> dict:
    role = args.get("role", "any")
    period = args.get("period", "all")
    user = ctx.user
    managed_ws = active_managed_workspace_ids(user)
    collab_ids = set(
        EventCollaborator.objects.filter(user=user).values_list("event_id", flat=True)
    )
    participant_ids = set(
        RSVP.objects.filter(user=user)
        .exclude(status=RSVP.STATUS_CANCELLED)
        .values_list("event_id", flat=True)
    )
    organizer_q = Q(workspace_id__in=managed_ws) | Q(id__in=collab_ids)
    participant_q = Q(id__in=participant_ids)
    if role == "organizer":
        scope_q = organizer_q
    elif role == "participant":
        scope_q = participant_q
    else:
        scope_q = organizer_q | participant_q

    queryset = Event.objects.filter(scope_q).select_related("workspace")
    now = timezone.now()
    if period == "upcoming":
        queryset = queryset.filter(ends_at__gte=now).order_by("starts_at", "id")
    elif period == "past":
        queryset = queryset.filter(ends_at__lt=now).order_by("-starts_at", "-id")
    else:
        queryset = queryset.order_by("-starts_at", "-id")

    page, next_cursor = ctx.paginate(queryset.distinct(), scope=f"{role}:{period}")
    items = []
    for event in page:
        roles = []
        if event.workspace_id in managed_ws or event.id in collab_ids:
            roles.append("organizer")
        if event.id in participant_ids:
            roles.append("participant")
        items.append(_event_summary(event, roles))
    return {"events": items, "nextCursor": next_cursor}


EVENT_SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "title": {"type": "string"},
        "starts_at": NULLABLE_STRING,
        "ends_at": NULLABLE_STRING,
        "timezone": {"type": "string"},
        "status": {"type": "string"},
        "visibility": {"type": "string"},
        "location": {"type": "string"},
        "community": NULLABLE_STRING,
        "my_roles": {"type": "array", "items": {"type": "string", "enum": ROLE_VALUES}},
    },
    "required": ["id", "title", "status", "my_roles"],
    "additionalProperties": False,
}

LIST_EVENTS = register(
    Tool(
        name="list_events",
        title="Moje akce",
        description=(
            "Seznam akcí, které uživatel pořádá (správce komunity nebo spolupořadatel) "
            "nebo na které je přihlášený. Filtr podle role a období, stránkování."
        ),
        required_scope=READ_SCOPE,
        domain=DOMAIN_CODE,
        handler=_list_events,
        paginated=True,
        input_schema={
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "enum": ["any", "organizer", "participant"],
                    "description": "any (výchozí), organizer nebo participant.",
                },
                "period": {
                    "type": "string",
                    "enum": ["all", "upcoming", "past"],
                    "description": "all (výchozí), upcoming nebo past.",
                },
            },
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {"events": {"type": "array", "items": EVENT_SUMMARY_SCHEMA}},
            "required": ["events"],
            "additionalProperties": False,
        },
    )
)


# --- volné texty -----------------------------------------------------------
# Krátká pole (název, místo, komunita) se vydávají, ale bez e-mailů a
# telefonních čísel. Dlouhé volné texty (popis, místo srazu) se dočasně
# nevydávají vůbec: mohou obsahovat osobní údaje, které nelze spolehlivě
# odstranit.
_EMAIL_RE = re.compile(r"[^\s@<>()\[\],;:\"']+@[^\s@<>()\[\],;:\"']+\.[a-z]{2,}", re.I)
_PHONE_RE = re.compile(r"(?<![\w])\+?\d(?:[\s./-]?\d){7,}(?![\w])")
REDACTED = "[skryto]"


def safe_text(value: str | None) -> str:
    text = _EMAIL_RE.sub(REDACTED, value or "")
    return _PHONE_RE.sub(REDACTED, text)


# --- agregace s potlačením malých skupin ----------------------------------
SMALL_GROUP_THRESHOLD = 5
SUPPRESSED = f"<{SMALL_GROUP_THRESHOLD}"


def suppress_counts(counts: dict[str, int]) -> dict[str, int | str]:
    """Počty 1 až 4 se nahradí "<5". Pokud by se potlačená hodnota dala
    dopočítat z ostatních (právě jedna potlačená buňka), potlačí se
    i nejmenší další nenulová buňka."""
    hidden = {k for k, v in counts.items() if 0 < v < SMALL_GROUP_THRESHOLD}
    if len(hidden) == 1:
        rest = sorted((v, k) for k, v in counts.items() if v > 0 and k not in hidden)
        if rest:
            hidden.add(rest[0][1])
    return {k: (SUPPRESSED if k in hidden else v) for k, v in counts.items()}


def suppress_total(total: int) -> int | str:
    return SUPPRESSED if 0 < total < SMALL_GROUP_THRESHOLD else total


COUNT_VALUE = {"type": ["integer", "string"], "minimum": 0, "pattern": f"^{SUPPRESSED}$"}


def _count_map(keys) -> dict:
    return {
        "type": "object",
        "properties": {key: COUNT_VALUE for key in keys},
        "additionalProperties": False,
    }


def registration_summary(event: Event) -> dict:
    rsvps = RSVP.objects.filter(event=event).exclude(status=RSVP.STATUS_CANCELLED)
    rows = list(rsvps.values_list("status", "payment_status", "attended", "is_organizer"))
    participants = [r for r in rows if not r[3]]

    def tally(index, keys):
        return suppress_counts({k: sum(1 for r in participants if r[index] == k) for k in keys})

    return {
        "total": suppress_total(len(participants)),
        "organizers": suppress_total(len(rows) - len(participants)),
        "by_status": tally(0, STATUS_KEYS),
        "by_payment": tally(1, PAYMENT_KEYS),
        "attendance": suppress_counts(
            {
                "attended": sum(1 for r in participants if r[2] is True),
                "no_show": sum(1 for r in participants if r[2] is False),
                "unknown": sum(1 for r in participants if r[2] is None),
            }
        ),
    }


STATUS_KEYS = [
    RSVP.STATUS_YES,
    RSVP.STATUS_MAYBE,
    RSVP.STATUS_NO,
    RSVP.STATUS_WAITLIST,
    RSVP.STATUS_PENDING_APPROVAL,
]
PAYMENT_KEYS = [key for key, _label in RSVP.PAYMENT_CHOICES]
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "total": COUNT_VALUE,
        "organizers": COUNT_VALUE,
        "by_status": _count_map(STATUS_KEYS),
        "by_payment": _count_map(PAYMENT_KEYS),
        "attendance": _count_map(["attended", "no_show", "unknown"]),
    },
    "required": ["total", "organizers", "by_status", "by_payment", "attendance"],
    "additionalProperties": False,
}


# --- get_event -------------------------------------------------------------
def _get_event(ctx: ToolContext, args: dict) -> dict:
    event, manager, rsvp = load_event(ctx, args["event_id"])
    roles = (["organizer"] if manager else []) + (["participant"] if rsvp else [])
    return {
        **_event_summary(event, roles),
        "difficulty": event.difficulty,
        "capacity": event.capacity,
        "waitlist_enabled": event.waitlist_enabled,
        "requires_approval": event.requires_approval,
        "registration_opens_at": _iso(event.registration_opens_at),
        "registration_closes_at": _iso(event.registration_closes_at),
        "price": (
            {"amount": str(event.price_amount), "currency": event.price_currency}
            if event.price_amount is not None
            else None
        ),
        "my_registration": (
            {"status": rsvp.status, "waitlist_position": rsvp.waitlist_position}
            if rsvp
            else None
        ),
        "registration_summary": registration_summary(event) if manager else None,
    }


GET_EVENT = register(
    Tool(
        name="get_event",
        title="Detail akce",
        description=(
            "Detail akce, kterou uživatel pořádá nebo na kterou je přihlášený. "
            "Pořadatel navíc vidí souhrnné počty přihlášek (malé skupiny jako <5). "
            "Popis akce a místo srazu se zatím nevydávají."
        ),
        required_scope=READ_SCOPE,
        domain=DOMAIN_CODE,
        handler=_get_event,
        input_schema={
            "type": "object",
            "properties": {"event_id": EVENT_ID_SCHEMA},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                **EVENT_SUMMARY_SCHEMA["properties"],
                "difficulty": {"type": "string"},
                "capacity": {"type": ["integer", "null"]},
                "waitlist_enabled": {"type": "boolean"},
                "requires_approval": {"type": "boolean"},
                "registration_opens_at": NULLABLE_STRING,
                "registration_closes_at": NULLABLE_STRING,
                "price": {"type": ["object", "null"]},
                "my_registration": {"type": ["object", "null"]},
                "registration_summary": {**SUMMARY_SCHEMA, "type": ["object", "null"]},
            },
            "required": ["id", "title", "my_roles"],
            "additionalProperties": False,
        },
    )
)


# --- list_registrations ----------------------------------------------------
def _list_registrations(ctx: ToolContext, args: dict) -> dict:
    event, manager, _rsvp = load_event(ctx, args["event_id"])
    if not manager:
        # Účastník přehled ostatních nevidí ani v aplikaci.
        raise ToolPermissionDenied(NOT_FOUND_MESSAGE)
    # Jednotlivé přihlášky se externímu AI klientovi zatím nevydávají
    # (otevřená část A4); jen agregace s potlačením malých skupin.
    return {
        "event_id": event.public_id,
        "detail_available": False,
        "small_group_threshold": SMALL_GROUP_THRESHOLD,
        **registration_summary(event),
    }


LIST_REGISTRATIONS = register(
    Tool(
        name="list_registrations",
        title="Přihlášky na akci",
        description=(
            "Souhrnný stav přihlášek na akci, kterou uživatel pořádá: počty podle "
            "stavu, platby a účasti. Počty 1 až 4 se zobrazují jako <5. "
            "Jednotlivé přihlášky ani osobní údaje se nevydávají."
        ),
        required_scope=READ_SCOPE,
        domain=DOMAIN_CODE,
        handler=_list_registrations,
        input_schema={
            "type": "object",
            "properties": {"event_id": EVENT_ID_SCHEMA},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "detail_available": {"type": "boolean"},
                "small_group_threshold": {"type": "integer"},
                **SUMMARY_SCHEMA["properties"],
            },
            "required": ["event_id", "detail_available", "total", "by_status"],
            "additionalProperties": False,
        },
    )
)


# --- list_communities ------------------------------------------------------
def _list_communities(ctx: ToolContext, args: dict) -> dict:
    memberships = (
        WorkspaceMember.objects.filter(user=ctx.user, status=WorkspaceMember.STATUS_ACTIVE)
        .exclude(workspace__is_personal=True)
        .select_related("workspace")
        .order_by("workspace__name", "workspace_id")
    )
    page, next_cursor = ctx.paginate(memberships)
    return {
        "communities": [
            {
                "slug": m.workspace.slug,
                "name": safe_text(m.workspace.name),
                "my_role": m.role,
                "visibility": m.workspace.visibility,
            }
            for m in page
        ],
        "nextCursor": next_cursor,
    }


LIST_COMMUNITIES = register(
    Tool(
        name="list_communities",
        title="Moje komunity",
        description=(
            "Komunity, ve kterých je uživatel aktivním členem, a jeho role v nich "
            "(owner, admin, member)."
        ),
        required_scope=READ_SCOPE,
        domain=DOMAIN_CODE,
        handler=_list_communities,
        paginated=True,
        output_schema={
            "type": "object",
            "properties": {
                "communities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "slug": {"type": "string"},
                            "name": {"type": "string"},
                            "my_role": {"type": "string"},
                            "visibility": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["communities"],
            "additionalProperties": False,
        },
    )
)
