"""EventLink CRUD + viditelnost (interní / pro účastníky / veřejný).

Owner/co-creator vidí všechny linky (interní + veřejné), anon a
outsider jen `is_public=True`. Vytváření / update / delete jen
owner/co-creator.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from workspaces.models import Workspace, WorkspaceMember

from .models import Event, EventLink


def _u(email: str) -> User:
    return User.objects.create_user(
        email=email,
        password="test-alpine-2026",
        first_name="X",
        last_name="Y",
        email_verified=True,
    )


def _ws(owner: User, slug: str = "lws") -> Workspace:
    ws = Workspace.objects.create(slug=slug, name=slug.title())
    WorkspaceMember.objects.create(
        workspace=ws, user=owner, role=WorkspaceMember.ROLE_OWNER
    )
    return ws


def _ev(ws: Workspace, slug: str = "expedition") -> Event:
    starts = timezone.now() + timedelta(days=14)
    return Event.objects.create(
        workspace=ws,
        slug=slug,
        title="Expedice",
        starts_at=starts,
        ends_at=starts + timedelta(hours=4),
        status=Event.STATUS_PUBLISHED,
    )


class EventLinksTests(TestCase):
    def setUp(self) -> None:
        self.owner = _u("o@lk.com")
        self.outsider = _u("out@lk.com")
        self.ws = _ws(self.owner, slug="linkws")
        self.event = _ev(self.ws, slug="expedition")
        self.internal = EventLink.objects.create(
            event=self.event,
            title="Interní sheet",
            url="https://sheets.google.com/interni",
            is_public=False,
            sort_order=0,
        )
        self.public = EventLink.objects.create(
            event=self.event,
            title="Program",
            url="https://docs.google.com/program",
            is_public=True,
            sort_order=1,
        )
        self.client = APIClient()
        self.list_url = reverse(
            "events:event-links", args=[self.ws.slug, self.event.slug]
        )

    def test_owner_sees_both(self) -> None:
        self.client.force_authenticate(self.owner)
        resp = self.client.get(self.list_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 2)

    def test_anon_sees_only_public(self) -> None:
        resp = self.client.get(self.list_url)
        self.assertEqual(resp.status_code, 200)
        titles = [r["title"] for r in resp.data]
        self.assertEqual(titles, ["Program"])

    def test_outsider_sees_only_public(self) -> None:
        self.client.force_authenticate(self.outsider)
        resp = self.client.get(self.list_url)
        self.assertEqual(len(resp.data), 1)

    def test_owner_creates_link(self) -> None:
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            self.list_url,
            {"title": "Foto", "url": "https://photos.example/x", "is_public": True},
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(EventLink.objects.filter(event=self.event).count(), 3)

    def test_outsider_cannot_create(self) -> None:
        self.client.force_authenticate(self.outsider)
        resp = self.client.post(
            self.list_url,
            {"title": "x", "url": "https://x.example/"},
            format="json",
        )
        self.assertEqual(resp.status_code, 403)

    def test_owner_updates_and_deletes(self) -> None:
        detail_url = reverse(
            "events:event-link-detail",
            args=[self.ws.slug, self.event.slug, self.internal.pk],
        )
        self.client.force_authenticate(self.owner)
        # Toggle na public
        resp = self.client.patch(detail_url, {"is_public": True}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(EventLink.objects.get(pk=self.internal.pk).is_public)
        # Smaz
        resp = self.client.delete(detail_url)
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(EventLink.objects.filter(pk=self.internal.pk).exists())

    def test_outsider_gets_404_on_detail(self) -> None:
        detail_url = reverse(
            "events:event-link-detail",
            args=[self.ws.slug, self.event.slug, self.internal.pk],
        )
        self.client.force_authenticate(self.outsider)
        resp = self.client.patch(detail_url, {"title": "hack"}, format="json")
        self.assertEqual(resp.status_code, 404)


class EventLinkVisibilityTests(TestCase):
    """Tři úrovně viditelnosti — kontrola na backendu pro každou roli."""

    def setUp(self) -> None:
        from .models import RSVP, EventCollaborator

        self.RSVP = RSVP
        self.owner = _u("o@vis.test")
        self.cocreator = _u("co@vis.test")
        self.participant = _u("p@vis.test")
        self.cancelled = _u("c@vis.test")
        self.outsider = _u("x@vis.test")
        self.ws = _ws(self.owner, slug="visws")
        self.event = _ev(self.ws, slug="visev")
        EventCollaborator.objects.create(event=self.event, user=self.cocreator)
        RSVP.objects.create(event=self.event, user=self.participant, status=RSVP.STATUS_YES)
        RSVP.objects.create(event=self.event, user=self.cancelled, status=RSVP.STATUS_CANCELLED)
        for i, vis in enumerate(("internal", "participants", "public")):
            EventLink.objects.create(
                event=self.event, title=vis, url=f"https://x.example/{vis}",
                visibility=vis, sort_order=i,
            )
        self.url = reverse("events:event-links", args=["visws", "visev"])

    def _titles(self, user=None) -> list[str]:
        c = APIClient()
        if user is not None:
            c.force_authenticate(user)
        r = c.get(self.url)
        self.assertEqual(r.status_code, 200)
        return [row["title"] for row in r.data]

    def test_anon_sees_public_only(self) -> None:
        self.assertEqual(self._titles(), ["public"])

    def test_outsider_sees_public_only(self) -> None:
        self.assertEqual(self._titles(self.outsider), ["public"])

    def test_active_participant_sees_participants_and_public(self) -> None:
        self.assertEqual(self._titles(self.participant), ["participants", "public"])

    def test_cancelled_participant_sees_public_only(self) -> None:
        self.assertEqual(self._titles(self.cancelled), ["public"])

    def test_pending_approval_and_declined_see_public_only(self) -> None:
        rsvp = self.RSVP.objects.get(event=self.event, user=self.participant)
        for st in (self.RSVP.STATUS_PENDING_APPROVAL, self.RSVP.STATUS_NO):
            rsvp.status = st
            rsvp.save(update_fields=["status"])
            self.assertEqual(self._titles(self.participant), ["public"])

    def test_waitlist_sees_participants(self) -> None:
        rsvp = self.RSVP.objects.get(event=self.event, user=self.participant)
        rsvp.status = self.RSVP.STATUS_WAITLIST
        rsvp.save(update_fields=["status"])
        self.assertIn("participants", self._titles(self.participant))

    def test_participant_rsvp_on_other_event_does_not_count(self) -> None:
        other = _ev(self.ws, slug="jina")
        self.RSVP.objects.create(event=other, user=self.outsider, status=self.RSVP.STATUS_YES)
        self.assertEqual(self._titles(self.outsider), ["public"])

    def test_owner_and_cocreator_see_all(self) -> None:
        self.assertEqual(self._titles(self.owner), ["internal", "participants", "public"])
        self.assertEqual(self._titles(self.cocreator), ["internal", "participants", "public"])

    def test_default_visibility_is_internal(self) -> None:
        c = APIClient()
        c.force_authenticate(self.owner)
        r = c.post(self.url, {"title": "Nový", "url": "https://x.example/n"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["visibility"], "internal")
        self.assertFalse(r.data["is_public"])

    def test_owner_sets_participants_visibility(self) -> None:
        c = APIClient()
        c.force_authenticate(self.owner)
        r = c.post(
            self.url,
            {"title": "Sheet", "url": "https://x.example/s", "visibility": "participants"},
            format="json",
        )
        self.assertEqual(r.status_code, 201)
        link = EventLink.objects.get(pk=r.data["id"])
        self.assertEqual(link.visibility, "participants")
        self.assertFalse(link.is_public)
        detail = reverse("events:event-link-detail", args=["visws", "visev", link.pk])
        r = c.patch(detail, {"visibility": "public"}, format="json")
        self.assertEqual(r.status_code, 200)
        link.refresh_from_db()
        self.assertTrue(link.is_public)
        r = c.patch(detail, {"visibility": "internal"}, format="json")
        link.refresh_from_db()
        self.assertEqual((link.visibility, link.is_public), ("internal", False))

    def test_invalid_visibility_rejected(self) -> None:
        c = APIClient()
        c.force_authenticate(self.owner)
        r = c.post(
            self.url,
            {"title": "x", "url": "https://x.example/", "visibility": "everyone"},
            format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_non_manager_cannot_change_visibility(self) -> None:
        link = EventLink.objects.get(event=self.event, visibility="internal")
        detail = reverse("events:event-link-detail", args=["visws", "visev", link.pk])
        for user in (self.participant, self.outsider):
            c = APIClient()
            c.force_authenticate(user)
            r = c.patch(detail, {"visibility": "public"}, format="json")
            self.assertEqual(r.status_code, 404)
        link.refresh_from_db()
        self.assertEqual(link.visibility, "internal")


class EventLinkVisibilityMigrationTests(TestCase):
    """Datová migrace zachová význam stávajících odkazů."""

    def test_forwards_maps_is_public(self) -> None:
        from importlib import import_module

        from django.apps import apps as global_apps

        mig = import_module("events.migrations.0045_eventlink_visibility")
        owner = _u("o@mig.test")
        ev = _ev(_ws(owner, slug="migws"), slug="migev")
        pub = EventLink.objects.create(event=ev, title="p", url="https://x.example/p", visibility="public")
        intern = EventLink.objects.create(event=ev, title="i", url="https://x.example/i")
        # Simulace stavu před migrací: všechny řádky mají výchozí visibility.
        EventLink.objects.filter(pk=pub.pk).update(visibility="internal", is_public=True)
        mig.forwards(global_apps, None)
        pub.refresh_from_db()
        intern.refresh_from_db()
        self.assertEqual(pub.visibility, "public")
        self.assertEqual(intern.visibility, "internal")
