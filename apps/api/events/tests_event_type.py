"""Typ akce (C8): volitelné pole, výchozí „Neurčeno“, validace,
oprávnění, duplikace a typ v přehledu referencí tvůrce.

Fiktivní uživatelé, žádné skutečné osobní údaje.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from events.models import RSVP, Event, EventFeedback
from workspaces.models import Workspace
from workspaces.models import WorkspaceMember as M


def _user(tag: str) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="Test-heslo-123",
        first_name=tag.capitalize(), last_name="Testová", email_verified=True,
    )


def _event(ws: Workspace, slug: str, **extra) -> Event:
    s = timezone.now() + timedelta(days=30)
    return Event.objects.create(
        workspace=ws, slug=slug, title=f"Akce {slug}", starts_at=s,
        ends_at=s + timedelta(hours=4), status=Event.STATUS_PUBLISHED, **extra,
    )


class EventTypeTests(TestCase):
    def setUp(self) -> None:
        self.owner = _user("tvurce")
        self.member = _user("clen")
        self.outsider = _user("cizi")
        self.ws = Workspace.objects.create(slug="c8-ws", name="C8")
        M.objects.create(workspace=self.ws, user=self.owner, role=M.ROLE_OWNER)
        M.objects.create(workspace=self.ws, user=self.member, role=M.ROLE_MEMBER)
        self.event = _event(self.ws, "vylet")
        self.client = APIClient()

    def _patch(self, user, data, event=None):
        self.client.force_authenticate(user)
        ev = event or self.event
        return self.client.patch(
            reverse("events:update", kwargs={"workspace_slug": ev.workspace.slug, "event_slug": ev.slug}),
            data, format="json",
        )

    def test_existing_events_stay_unset(self) -> None:
        self.assertEqual(self.event.event_type, "")

    def test_create_with_type(self) -> None:
        self.client.force_authenticate(self.owner)
        s = timezone.now() + timedelta(days=40)
        r = self.client.post(reverse("events:create", kwargs={"workspace_slug": "c8-ws"}), {
            "slug": "zavod", "title": "Závod", "starts_at": s.isoformat(),
            "ends_at": (s + timedelta(hours=3)).isoformat(), "event_type": "race",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["event_type"], "race")
        self.assertEqual(Event.objects.get(slug="zavod").event_type, "race")

    def test_create_without_type_is_unset(self) -> None:
        self.client.force_authenticate(self.owner)
        s = timezone.now() + timedelta(days=40)
        r = self.client.post(reverse("events:create", kwargs={"workspace_slug": "c8-ws"}), {
            "slug": "bez-typu", "title": "Bez typu", "starts_at": s.isoformat(),
            "ends_at": (s + timedelta(hours=3)).isoformat(),
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Event.objects.get(slug="bez-typu").event_type, "")

    def test_update_valid_and_reset(self) -> None:
        r = self._patch(self.owner, {"event_type": "training"})
        self.assertEqual(r.status_code, 200, r.content)
        self.event.refresh_from_db()
        self.assertEqual(self.event.event_type, "training")
        self.assertEqual(self._patch(self.owner, {"event_type": ""}).status_code, 200)
        self.event.refresh_from_db()
        self.assertEqual(self.event.event_type, "")

    def test_invalid_value_rejected(self) -> None:
        for bad in ("hard", "Závod", "community", "x" * 30):
            r = self._patch(self.owner, {"event_type": bad})
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("event_type", r.json())
        self.event.refresh_from_db()
        self.assertEqual(self.event.event_type, "")

    def test_type_independent_of_difficulty(self) -> None:
        r = self._patch(self.owner, {"event_type": "trek", "difficulty": "hard"})
        self.assertEqual(r.status_code, 200, r.content)
        self.event.refresh_from_db()
        self.assertEqual((self.event.event_type, self.event.difficulty), ("trek", "hard"))

    def test_non_manager_cannot_change_type(self) -> None:
        for u in (self.member, self.outsider):
            self.assertIn(self._patch(u, {"event_type": "race"}).status_code, (403, 404))
        self.event.refresh_from_db()
        self.assertEqual(self.event.event_type, "")

    def test_duplicate_keeps_type(self) -> None:
        self.event.event_type = Event.EVENT_TYPE_CAMP
        self.event.save(update_fields=["event_type"])
        self.client.force_authenticate(self.owner)
        r = self.client.post(reverse("events:duplicate", kwargs={"workspace_slug": "c8-ws", "event_slug": "vylet"}))
        self.assertIn(r.status_code, (200, 201), r.content)
        copy = Event.objects.exclude(pk=self.event.pk).get(workspace=self.ws, title=self.event.title)
        self.assertEqual(copy.event_type, Event.EVENT_TYPE_CAMP)


class ReferencesEventTypeTests(TestCase):
    def test_references_include_type_and_stay_isolated(self) -> None:
        a, b, p = _user("tvurce-a"), _user("tvurce-b"), _user("ucastnik")
        wa = Workspace.objects.create(slug="c8-a", name="A")
        wb = Workspace.objects.create(slug="c8-b", name="B")
        M.objects.create(workspace=wa, user=a, role=M.ROLE_OWNER)
        M.objects.create(workspace=wb, user=b, role=M.ROLE_OWNER)
        for ws, slug, et in ((wa, "zavod", "race"), (wa, "stara", ""), (wb, "cizi", "race")):
            e = _event(ws, slug, event_type=et)
            r = RSVP.objects.create(event=e, user=p, status=RSVP.STATUS_YES)
            EventFeedback.objects.create(rsvp=r, event=e, email=p.email, name="Ú", rating=5)
        c = APIClient()
        c.force_authenticate(a)
        rows = c.get(reverse("accounts:creator-references")).json()
        self.assertEqual(sorted((x["event_slug"], x["event_type"]) for x in rows),
                         [("stara", ""), ("zavod", "race")])
