"""Zjednodušená tvorba akce (PRD OLAF Events, část B, B1-B3, B7).

Společná doménová služba pro jednoduchou tvorbu akce z webové aplikace
i přes MCP. Nevzniká druhý datový model: z několika základních údajů
(název, datum/čas, místo, odkaz na trasu, krátký popis) sestaví běžný
zápis akce se základní stránkou (bloky hero, text, mapa) a uloží ho
stejnou cestou jako plný formulář (``views._create_event``). Další
funkce se pak do stejné akce doplňují v editoru.

Viditelnost se neurčuje automaticky: akce vzniká jako koncept, pokud
uživatel výslovně nezvolí zveřejnění (stejná pravidla jako u ostatních
akcí).
"""
from __future__ import annotations

import re
import secrets
import zoneinfo
from datetime import timedelta

from django.utils.text import slugify
from rest_framework import serializers

from workspaces.validators import SLUG_MAX_LENGTH

from .models import Event

# Když uživatel nevyplní konec, akce trvá výchozí dobu od začátku.
DEFAULT_DURATION = timedelta(hours=3)
TITLE_MAX = 200
LOCATION_MAX = 300
# Stejné jako dosavadní limit MCP; webový formulář nabízí krátký popis (2000).
DESCRIPTION_MAX = 10000
# Shodné s délkou polí modelu (location_url, tz).
MAP_URL_MAX = Event._meta.get_field("location_url").max_length
TZ_MAX = Event._meta.get_field("tz").max_length


class SimpleEventSerializer(serializers.Serializer):
    """Vstup jednoduchého formuláře (B1)."""

    title = serializers.CharField(max_length=TITLE_MAX)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(required=False, allow_null=True)
    tz = serializers.CharField(max_length=TZ_MAX, required=False, allow_blank=True)
    location_text = serializers.CharField(
        max_length=LOCATION_MAX, required=False, allow_blank=True
    )
    map_url = serializers.URLField(
        max_length=MAP_URL_MAX, required=False, allow_blank=True
    )
    description = serializers.CharField(
        max_length=DESCRIPTION_MAX, required=False, allow_blank=True
    )
    publish = serializers.BooleanField(required=False, default=False)

    def validate_tz(self, value: str) -> str:
        if value:
            try:
                zoneinfo.ZoneInfo(value)
            except (zoneinfo.ZoneInfoNotFoundError, ValueError) as exc:
                raise serializers.ValidationError("Neznámé časové pásmo.") from exc
        return value

    def validate_map_url(self, value: str) -> str:
        if value and not value.lower().startswith(("https://", "http://")):
            raise serializers.ValidationError("Odkaz musí začínat https://.")
        return value

    def validate(self, attrs):
        ends = attrs.get("ends_at")
        if ends is not None and ends < attrs["starts_at"]:
            raise serializers.ValidationError(
                {"ends_at": "Konec nesmí být před začátkem."}
            )
        return attrs


def unique_slug(workspace, title: str) -> str:
    max_length = Event._meta.get_field("slug").max_length
    base = re.sub(r"[^a-z0-9]+", "-", slugify(title)).strip("-")
    base = (base or "akce")[: max_length - 8].strip("-") or "akce"
    candidate, number = base, 2
    while Event.all_objects.filter(workspace=workspace, slug=candidate).exists():
        candidate = f"{base}-{number}"
        number += 1
        if number > 50:  # velmi nepravděpodobné; zkrátí hledání
            candidate = f"{base}-{secrets.token_hex(3)}"
            break
    return candidate


def with_random_suffix(slug: str) -> str:
    """Náhradní slug pro souběžné vytvoření akce se stejným názvem."""
    return f"{slug[: SLUG_MAX_LENGTH - 7].rstrip('-')}-{secrets.token_hex(3)}"


def _block_id() -> str:
    return f"simple-{secrets.token_hex(6)}"


def landing_blocks(*, map_url: str = "") -> list[dict]:
    """Hotová základní stránka akce (B2).

    Úvod (hero) čerpá z údajů akce: název, krátký popis jako podtitul,
    termín a místo (dlaždice), tlačítko přihlášení. Při zadaném odkazu
    přibude mapa trasy. Údaje se tak neduplikují: úprava akce v editoru
    se na stránce projeví sama.
    """
    blocks = [
        {"id": _block_id(), "type": "hero", "payload": {"show_dates": True, "show_location": True}}
    ]
    if map_url:
        blocks.append(
            {"id": _block_id(), "type": "map", "payload": {"title": "Trasa", "map_url": map_url}}
        )
    return blocks


def event_payload(workspace, data: dict) -> dict:
    """Zápis běžné akce (EventWriteSerializer) z ověřených jednoduchých údajů."""
    starts = data["starts_at"]
    ends = data.get("ends_at") or starts + DEFAULT_DURATION
    description = data.get("description", "")
    map_url = data.get("map_url", "")
    payload = {
        "slug": unique_slug(workspace, data["title"]),
        "title": data["title"],
        "starts_at": starts.isoformat(),
        "ends_at": ends.isoformat(),
        "location_text": data.get("location_text", ""),
        "location_url": map_url,
        "description": description,
        "blocks": landing_blocks(map_url=map_url),
        "status": Event.STATUS_PUBLISHED if data.get("publish") else Event.STATUS_DRAFT,
    }
    if data.get("tz"):
        payload["tz"] = data["tz"]
    return payload
