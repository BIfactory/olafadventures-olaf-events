"""Požadavky registrace z pohledu účastníka (C3).

- `events.requirements`: stavy dokumentů a smlouvy (sdílené s dashboardem
  a přehledem „Moje registrace").
- `rsvp/documents/` vrací účastníkovi i zamítnutí jeho dokumentu.
"""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from contracts.models import ContractTemplate, EventContract, RSVPContract
from workspaces.models import Workspace, WorkspaceMember

from .models import RSVP, Event, RSVPDocument
from .requirements import contract_state, required_document_states


def _user(email: str) -> User:
    return User.objects.create_user(
        email=email, password="alpine-hike-2026", email_verified=True
    )


class RequirementsTests(TestCase):
    def setUp(self) -> None:
        self.owner = _user("owner@rq.test")
        self.me = _user("me@rq.test")
        self.ws = Workspace.objects.create(slug="rqws", name="Rq")
        WorkspaceMember.objects.create(
            workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER
        )
        starts = timezone.now() + timedelta(days=10)
        self.event = Event.objects.create(
            workspace=self.ws,
            slug="rqev",
            title="Akce",
            starts_at=starts,
            ends_at=starts + timedelta(hours=3),
            status=Event.STATUS_PUBLISHED,
            required_documents=[
                {"key": "a", "label": "A", "required": True},
                {"key": "b", "label": "B", "required": True},
                {"key": "c", "label": "C", "required": True},
                {"key": "d", "label": "D", "required": True},
                {"key": "opt", "label": "Volitelný", "required": False},
            ],
        )
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.me, status=RSVP.STATUS_YES
        )

    def test_document_states(self) -> None:
        now = timezone.now()
        RSVPDocument.objects.create(rsvp=self.rsvp, key="b", file="b.pdf")
        RSVPDocument.objects.create(
            rsvp=self.rsvp, key="c", file="c.pdf", verified_at=now
        )
        RSVPDocument.objects.create(
            rsvp=self.rsvp, key="d", file="d.pdf",
            rejected_at=now, reject_reason="Prošlá platnost",
        )
        states = {d["key"]: d for d in required_document_states(self.rsvp)}
        self.assertEqual(set(states), {"a", "b", "c", "d"})  # bez volitelného
        self.assertEqual(states["a"]["state"], "missing")
        self.assertEqual(states["b"]["state"], "pending")
        self.assertEqual(states["c"]["state"], "verified")
        self.assertEqual(states["d"]["state"], "rejected")
        self.assertEqual(states["d"]["reject_reason"], "Prošlá platnost")
        self.assertEqual(states["c"]["reject_reason"], "")

    def test_contract_states(self) -> None:
        self.assertIsNone(contract_state(self.rsvp))
        tpl = ContractTemplate.objects.create(workspace=self.ws, name="S")
        ec = EventContract.objects.create(event=self.event, template=tpl)
        self.rsvp.refresh_from_db()
        self.assertEqual(contract_state(self.rsvp)["status"], "not_sent")
        rc = RSVPContract.objects.create(
            rsvp=self.rsvp, event_contract=ec,
            status=RSVPContract.STATUS_SENT,
            signing_url="https://podpis.example.test/x",
        )
        st = contract_state(self.rsvp)
        self.assertEqual(st["status"], "sent")
        self.assertEqual(st["signing_url"], "https://podpis.example.test/x")
        rc.status = RSVPContract.STATUS_SIGNED
        rc.signed_at = timezone.now()
        rc.save()
        st = contract_state(self.rsvp)
        self.assertEqual(st["status"], "signed")
        self.assertEqual(st["signing_url"], "")
        self.assertIsNotNone(st["signed_at"])


class ParticipantDocumentsApiTests(TestCase):
    def setUp(self) -> None:
        self.owner = _user("owner@pd.test")
        self.me = _user("me@pd.test")
        self.ws = Workspace.objects.create(slug="pdws", name="Pd")
        WorkspaceMember.objects.create(
            workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER
        )
        starts = timezone.now() + timedelta(days=10)
        self.event = Event.objects.create(
            workspace=self.ws, slug="pdev", title="Akce",
            starts_at=starts, ends_at=starts + timedelta(hours=3),
            status=Event.STATUS_PUBLISHED,
            required_documents=[{"key": "a", "label": "A", "required": True}],
        )
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.me, status=RSVP.STATUS_YES
        )
        self.url = reverse(
            "events:rsvp-documents",
            kwargs={"workspace_slug": "pdws", "event_slug": "pdev"},
        )

    def test_participant_sees_rejection(self) -> None:
        RSVPDocument.objects.create(
            rsvp=self.rsvp, key="a", file="a.pdf",
            rejected_at=timezone.now(), rejected_by=self.owner,
            reject_reason="Nečitelné",
        )
        c = APIClient()
        c.force_authenticate(self.me)
        r = c.get(self.url)
        self.assertEqual(r.status_code, 200)
        up = r.json()["uploaded"][0]
        self.assertIsNotNone(up["rejected_at"])
        self.assertEqual(up["reject_reason"], "Nečitelné")
        self.assertIsNone(up["verified_at"])
        # Kdo nevlastní tuto registraci, nic nevidí.
        other = _user("other@pd.test")
        c.force_authenticate(other)
        self.assertEqual(c.get(self.url).status_code, 404)
