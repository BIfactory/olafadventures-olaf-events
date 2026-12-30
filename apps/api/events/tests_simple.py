"""Zjednodušená tvorba akce (PRD OLAF Events B1-B3). Jen fiktivní data."""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from audit.models import AuditLog
from events.models import RSVP, Event
from events.simple import DEFAULT_DURATION
from workspaces.models import Workspace, WorkspaceMember

MAP = "https://mapy.cz/s/fiktivni-trasa"


def make_user(email):
    return User.objects.create_user(email=email, password="fiktivni-heslo-e1f", first_name="Test")


class SimpleBase(TestCase):
    def setUp(self):
        self.owner = make_user("e1f.vlastnik@example.invalid")
        self.member = make_user("e1f.clen@example.invalid")
        self.ws = Workspace.objects.create(slug="e1f-komunita", name="Komunita E1f")
        WorkspaceMember.objects.create(workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER)
        WorkspaceMember.objects.create(workspace=self.ws, user=self.member, role=WorkspaceMember.ROLE_MEMBER)
        self.client = APIClient()
        self.starts = (timezone.now() + timedelta(days=5)).replace(microsecond=0)

    def create(self, user=None, **data):
        if user is not None:
            self.client.force_authenticate(user)
        payload = {"title": "Sobotní výlet", "starts_at": self.starts.isoformat(), **data}
        return self.client.post(f"/api/events/{self.ws.slug}/create-simple/", payload, format="json")



class SimpleEventTests(SimpleBase):
    def test_minimum_creates_draft_with_landing(self):
        response = self.create(self.owner)
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(public_id=response.data["public_id"])
        self.assertEqual(event.status, Event.STATUS_DRAFT)  # není automaticky veřejná
        self.assertEqual(event.ends_at - event.starts_at, DEFAULT_DURATION)
        self.assertEqual([b["type"] for b in event.blocks], ["hero"])
        self.assertEqual(event.slug, "sobotni-vylet")
        # Stejná pravidla jako běžná tvorba: tvůrce je organizátor, audit aplikace.
        self.assertTrue(RSVP.objects.filter(event=event, user=self.owner, is_organizer=True).exists())
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_EVENT_CREATE, target_id=event.pk).exists())

    def test_full_simple_form_builds_page(self):
        response = self.create(
            self.owner,
            ends_at=(self.starts + timedelta(hours=6)).isoformat(),
            location_text="Ostravice",
            map_url=MAP,
            description="Dvě věty o výletu. Vezměte svačinu.",
            publish=True,
            tz="Europe/Prague",
        )
        self.assertEqual(response.status_code, 201, response.data)
        event = Event.objects.get(public_id=response.data["public_id"])
        self.assertEqual((event.status, event.visibility), (Event.STATUS_PUBLISHED, Event.VISIBILITY_PUBLIC))
        self.assertEqual([b["type"] for b in event.blocks], ["hero", "map"])
        self.assertEqual(event.blocks[0]["payload"], {"show_dates": True, "show_location": True})
        self.assertEqual(event.description, "Dvě věty o výletu. Vezměte svačinu.")  # podtitul úvodu
        self.assertEqual(event.blocks[1]["payload"]["map_url"], MAP)
        self.assertEqual((event.location_url, event.location_text, event.tz), (MAP, "Ostravice", "Europe/Prague"))

    def test_share_link_respects_draft(self):
        draft = self.create(self.owner).data
        published = self.create(self.owner, publish=True, title="Zveřejněný výlet").data
        anonymous = APIClient()
        self.assertTrue(anonymous.get(f"/api/events/e/{draft['public_id']}/").data.get("is_draft_preview"))
        landing = anonymous.get(f"/api/events/e/{published['public_id']}/").data
        self.assertEqual(landing["title"], "Zveřejněný výlet")
        self.assertNotIn("is_draft_preview", landing)

    def test_same_title_gets_unique_slug(self):
        first = self.create(self.owner).data
        second = self.create(self.owner).data
        self.assertNotEqual(first["slug"], second["slug"])
        self.assertEqual(Event.objects.filter(workspace=self.ws).count(), 2)

    def test_event_can_be_extended_later(self):
        created = self.create(self.owner).data
        response = self.client.patch(
            f"/api/events/{self.ws.slug}/{created['slug']}/update/",
            {"capacity": 12, "requires_approval": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        event = Event.objects.get(public_id=created["public_id"])
        self.assertEqual((event.capacity, event.requires_approval), (12, True))
        self.assertEqual(Event.objects.count(), 1)  # stejná akce, žádná kopie

    def test_permissions(self):
        self.assertEqual(self.create().status_code, 401)
        self.assertEqual(self.create(self.member).status_code, 403)
        outsider = make_user("e1f.cizi@example.invalid")
        self.assertEqual(self.create(outsider).status_code, 403)
        missing = self.client.post("/api/events/neexistuje/create-simple/", {}, format="json")
        self.assertEqual(missing.status_code, 404)
        self.assertFalse(Event.objects.exists())

    def test_validation(self):
        self.client.force_authenticate(self.owner)
        for data in (
            {"map_url": "javascript:alert(1)"},
            {"map_url": "ftp://fiktivni.example/trasa"},
            {"ends_at": (self.starts - timedelta(hours=1)).isoformat()},
            {"title": "x" * 201},
            {"title": ""},
            {"description": "x" * 10001},
            {"starts_at": "zitra"},
        ):
            response = self.create(**data)
            self.assertEqual(response.status_code, 400, data)
        self.assertFalse(Event.objects.exists())

    def test_unknown_fields_cannot_bypass_defaults(self):
        response = self.create(self.owner, status="published", visibility="invite_only", slug="vlastni")
        self.assertEqual(response.status_code, 201)
        event = Event.objects.get(public_id=response.data["public_id"])
        self.assertEqual((event.status, event.slug), (Event.STATUS_DRAFT, "sobotni-vylet"))

    @override_settings(MCP_ENABLED=False)
    def test_works_with_mcp_disabled(self):
        self.assertEqual(self.create(self.owner).status_code, 201)

    def test_full_create_unchanged(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            f"/api/events/{self.ws.slug}/create/",
            {"slug": "plny-formular", "title": "Plný formulář", "starts_at": self.starts.isoformat(),
             "ends_at": (self.starts + timedelta(hours=1)).isoformat()},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Event.objects.get(slug="plny-formular").blocks, [])


class SimpleEventEdgeTests(SimpleBase):
    def test_limits_match_model(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.create(map_url="https://mapy.cz/" + "a" * 500).status_code, 400)
        self.assertEqual(self.create(tz="Mars/Base").status_code, 400)
        self.assertEqual(self.create(tz="Europe/Prague").status_code, 201)

    def test_title_with_underscores_gets_valid_slug(self):
        response = self.create(self.owner, title="Výlet_na__Lysou")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["slug"], "vylet-na-lysou")

    def test_concurrent_slug_collision_retries(self):
        from unittest import mock

        from django.db import IntegrityError

        from events import views

        real = views._create_event
        calls = []

        def effect(request, workspace, payload):
            calls.append(payload["slug"])
            if len(calls) == 1:
                raise IntegrityError("kolize")
            return real(request, workspace, payload)

        with mock.patch.object(views, "_create_event", side_effect=effect):
            response = self.create(self.owner)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(calls[0], "sobotni-vylet")
        self.assertTrue(calls[1].startswith("sobotni-vylet-"))

    def test_collision_retry_with_long_title(self):
        from unittest import mock

        from django.db import IntegrityError

        from events import views

        real = views._create_event
        calls = []

        def effect(request, workspace, payload):
            calls.append(payload["slug"])
            if len(calls) == 1:
                raise IntegrityError("kolize")
            return real(request, workspace, payload)

        with mock.patch.object(views, "_create_event", side_effect=effect):
            response = self.create(self.owner, title="Velmi dlouhý název výletu " * 4)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertLessEqual(len(calls[1]), 50)
        self.assertEqual(Event.objects.count(), 1)


class SimpleEventTimezoneTests(SimpleBase):
    """Čas zadaný v Praze zůstane 9:00 v zimním (SEČ) i letním (SELČ) čase."""

    def test_prague_wall_time_winter_and_summer(self):
        from zoneinfo import ZoneInfo

        prague = ZoneInfo("Europe/Prague")
        cases = [
            ("Zimní sobota", "2027-01-02T09:00:00+01:00", 8),
            ("Letní sobota", "2027-07-17T09:00:00+02:00", 7),
        ]
        for title, starts_at, utc_hour in cases:
            response = self.create(self.owner, title=title, starts_at=starts_at, tz="Europe/Prague")
            self.assertEqual(response.status_code, 201, response.data)
            event = Event.objects.get(public_id=response.data["public_id"])
            self.assertEqual(event.tz, "Europe/Prague")
            self.assertEqual(event.starts_at.astimezone(ZoneInfo("UTC")).hour, utc_hour, title)
            local_start = event.starts_at.astimezone(prague)
            local_end = event.ends_at.astimezone(prague)
            self.assertEqual((local_start.hour, local_start.minute, local_start.weekday()), (9, 0, 5), title)
            self.assertEqual(local_end.hour, 12, title)  # výchozí délka 3 h
