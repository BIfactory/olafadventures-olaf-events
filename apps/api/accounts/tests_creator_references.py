"""`me/references/` — reference tvůrce (C6). Filtr podle akce běží na
klientovi nad těmito daty, proto zde držíme izolaci dat mezi tvůrci a
pole, podle kterých se filtruje (workspace_slug + event_slug)."""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from events.models import RSVP, Event, EventFeedback
from workspaces.models import Workspace, WorkspaceMember

from .models import User


def _user(tag: str) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234", email_verified=True
    )


def _event(ws: Workspace, slug: str, title: str) -> Event:
    s = timezone.now() - timedelta(days=5)
    return Event.objects.create(
        workspace=ws, slug=slug, title=title, starts_at=s,
        ends_at=s + timedelta(hours=3), status=Event.STATUS_PUBLISHED,
    )


def _feedback(event: Event, tag: str, rating: int) -> EventFeedback:
    u = _user(tag)
    rsvp = RSVP.objects.create(event=event, user=u, status=RSVP.STATUS_YES)
    return EventFeedback.objects.create(
        rsvp=rsvp, event=event, email=u.email, name=tag, rating=rating
    )


class CreatorReferencesTests(TestCase):
    def setUp(self) -> None:
        self.a = _user("tvurce-a")
        self.b = _user("tvurce-b")
        self.ws_a = Workspace.objects.create(slug="ws-a", name="A")
        self.ws_b = Workspace.objects.create(slug="ws-b", name="B")
        WorkspaceMember.objects.create(workspace=self.ws_a, user=self.a, role=WorkspaceMember.ROLE_OWNER)
        WorkspaceMember.objects.create(workspace=self.ws_b, user=self.b, role=WorkspaceMember.ROLE_OWNER)
        # Stejný název akce ve dvou komunitách — klient je rozliší klíčem.
        ev1 = _event(self.ws_a, "vylet", "Výlet")
        ev2 = _event(self.ws_a, "kemp", "Kemp")
        evb = _event(self.ws_b, "vylet", "Výlet")
        _feedback(ev1, "u1", 5)
        _feedback(ev2, "u2", 3)
        _feedback(evb, "u3", 4)
        self.url = reverse("accounts:creator-references")

    def _get(self, user):
        c = APIClient()
        c.force_authenticate(user)
        r = c.get(self.url)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def test_creator_sees_only_own_with_event_keys(self) -> None:
        rows = self._get(self.a)
        self.assertEqual(
            sorted((r["workspace_slug"], r["event_slug"]) for r in rows),
            [("ws-a", "kemp"), ("ws-a", "vylet")],
        )
        rows_b = self._get(self.b)
        self.assertEqual([(r["workspace_slug"], r["event_slug"]) for r in rows_b], [("ws-b", "vylet")])

    def test_member_and_outsider_see_nothing(self) -> None:
        member = _user("clen")
        WorkspaceMember.objects.create(workspace=self.ws_a, user=member, role=WorkspaceMember.ROLE_MEMBER)
        self.assertEqual(self._get(member), [])
        self.assertEqual(self._get(_user("cizi")), [])

    def test_anonymous_blocked(self) -> None:
        self.assertIn(APIClient().get(self.url).status_code, (401, 403))
