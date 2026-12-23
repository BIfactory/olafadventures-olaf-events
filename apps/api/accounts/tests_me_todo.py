"""Dashboard `me/todo/` feed coverage.

The endpoint had zero tests until now. It powers the "Čeká na tebe"
card on /dashboard so a regression here is immediately visible to
participants — exactly the kind of surface to lock down.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from events.models import RSVP, Event, RSVPDocument
from workspaces.models import Workspace, WorkspaceMember

from .models import User


def _make_user(email: str = "u@t.com") -> User:
    return User.objects.create_user(
        email=email,
        password="alpine-hike-2026",
        first_name="X",
        last_name="Y",
        email_verified=True,
    )


def _make_workspace(owner: User, slug: str = "ws") -> Workspace:
    ws = Workspace.objects.create(
        slug=slug, name=slug.title(), payment_iban="CZ65"
    )
    WorkspaceMember.objects.create(
        workspace=ws, user=owner, role=WorkspaceMember.ROLE_OWNER
    )
    return ws


def _make_event(ws: Workspace, **overrides) -> Event:
    starts = overrides.pop("starts_at", timezone.now() + timedelta(days=14))
    defaults = {
        "slug": "ev",
        "title": "Camp",
        "starts_at": starts,
        "ends_at": overrides.pop("ends_at", starts + timedelta(hours=4)),
        "status": Event.STATUS_PUBLISHED,
        "location_text": "Beskydy",
    }
    defaults.update(overrides)
    return Event.objects.create(workspace=ws, **defaults)


class MeTodoBaseTests(TestCase):
    def setUp(self) -> None:
        self.owner = _make_user("owner@t.com")
        self.me = _make_user("me@t.com")
        self.ws = _make_workspace(self.owner)
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def test_no_rsvps_returns_empty_list(self) -> None:
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), [])

    def test_anon_blocked(self) -> None:
        client = APIClient()
        r = client.get(self.url)
        self.assertIn(r.status_code, (401, 403))


class MeTodoPaymentTests(TestCase):
    def setUp(self) -> None:
        self.owner = _make_user("owner@p.com")
        self.me = _make_user("me@p.com")
        self.ws = _make_workspace(self.owner, slug="payws")
        self.event = _make_event(self.ws, slug="payev")
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def test_pending_payment_surfaces(self) -> None:
        RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=Decimal("2500.00"),
            payment_currency="CZK",
            variable_symbol="20240001",
        )
        body = self.client.get(self.url).json()
        self.assertEqual(len(body), 1)
        item = body[0]
        self.assertEqual(item["kind"], "payment")
        self.assertEqual(item["amount"], "2500.00")
        self.assertEqual(item["currency"], "CZK")
        self.assertEqual(item["variable_symbol"], "20240001")
        self.assertEqual(item["workspace_slug"], self.ws.slug)
        self.assertEqual(item["event_slug"], self.event.slug)
        self.assertEqual(item["iban"], "CZ65")

    def test_paid_rsvp_does_not_surface(self) -> None:
        RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PAID,
            payment_due_amount=Decimal("2500.00"),
            paid_at=timezone.now(),
        )
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_payment_with_no_due_amount_skipped(self) -> None:
        # Free events have payment_due_amount=None — even if status is
        # somehow PENDING, no QR can be generated, so don't dangle a
        # todo without a target.
        RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=None,
        )
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_cancelled_rsvp_excluded(self) -> None:
        RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_CANCELLED,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=Decimal("2500.00"),
        )
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_no_status_rsvp_excluded(self) -> None:
        # STATUS_NO (declined) shouldn't drag pending payments back.
        RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_NO,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=Decimal("100.00"),
        )
        self.assertEqual(self.client.get(self.url).json(), [])


class MeTodoDocumentTests(TestCase):
    def setUp(self) -> None:
        self.owner = _make_user("owner@d.com")
        self.me = _make_user("me@d.com")
        self.ws = _make_workspace(self.owner, slug="docws")
        # Three documents: liability is required, hike-pass too,
        # extra-photo is optional (required=False).
        self.event = _make_event(
            self.ws,
            slug="docev",
            required_documents=[
                {"key": "liability", "label": "Souhlas s odpovědností", "required": True},
                {"key": "hike-pass", "label": "Horský průkaz", "required": True},
                {"key": "extra-photo", "label": "Bonus foto", "required": False},
            ],
        )
        self.rsvp = RSVP.objects.create(
            event=self.event,
            user=self.me,
            status=RSVP.STATUS_YES,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def test_all_required_docs_missing_returns_one_per_doc(self) -> None:
        items = self.client.get(self.url).json()
        kinds = [i["kind"] for i in items]
        self.assertEqual(kinds, ["document", "document"])
        labels = sorted(i["doc_label"] for i in items)
        # Optional doc must NOT appear.
        self.assertEqual(labels, ["Horský průkaz", "Souhlas s odpovědností"])

    def test_uploaded_doc_drops_off(self) -> None:
        RSVPDocument.objects.create(
            rsvp=self.rsvp, key="liability", file="x.pdf"
        )
        items = self.client.get(self.url).json()
        keys = [i["doc_key"] for i in items]
        # liability gone, hike-pass still pending.
        self.assertEqual(keys, ["hike-pass"])

    def test_optional_doc_never_shows(self) -> None:
        # Even before any upload, an optional doc shouldn't be in the
        # todo. Sanity-check by ensuring it's never returned regardless
        # of upload state.
        items = self.client.get(self.url).json()
        self.assertNotIn("extra-photo", [i["doc_key"] for i in items])

    def test_doc_with_missing_key_silently_skipped(self) -> None:
        # Defensive: a misconfigured doc spec ({} or {"required": True}
        # without a key) shouldn't break the dashboard.
        self.event.required_documents = [
            {"label": "Cosi", "required": True},  # no key → silent skip
            {"key": "valid", "label": "OK", "required": True},
        ]
        self.event.save(update_fields=["required_documents"])
        items = self.client.get(self.url).json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["doc_key"], "valid")


class MeTodoOrderingTests(TestCase):
    def setUp(self) -> None:
        self.owner = _make_user("owner@o.com")
        self.me = _make_user("me@o.com")
        self.ws = _make_workspace(self.owner, slug="ordws")
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def test_payment_sorts_before_documents_for_same_event(self) -> None:
        event = _make_event(self.ws, slug="oe")
        event.required_documents = [
            {"key": "liability", "label": "Souhlas", "required": True},
        ]
        event.save(update_fields=["required_documents"])
        RSVP.objects.create(
            event=event,
            user=self.me,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=Decimal("100.00"),
        )
        kinds = [i["kind"] for i in self.client.get(self.url).json()]
        self.assertEqual(kinds, ["payment", "document"])

    def test_earlier_event_sorts_first_within_same_kind(self) -> None:
        now = timezone.now()
        e_soon = _make_event(
            self.ws,
            slug="soon",
            starts_at=now + timedelta(days=7),
            ends_at=now + timedelta(days=7, hours=4),
        )
        e_later = _make_event(
            self.ws,
            slug="later",
            starts_at=now + timedelta(days=30),
            ends_at=now + timedelta(days=30, hours=4),
        )
        for event in (e_later, e_soon):
            RSVP.objects.create(
                event=event,
                user=self.me,
                status=RSVP.STATUS_YES,
                payment_status=RSVP.PAYMENT_PENDING,
                payment_due_amount=Decimal("100.00"),
            )
        items = self.client.get(self.url).json()
        # The sooner event lists first.
        self.assertEqual(items[0]["event_slug"], "soon")
        self.assertEqual(items[1]["event_slug"], "later")


class MeTodoMultiUserIsolationTests(TestCase):
    """The endpoint MUST scope to request.user — under no circumstances
    should one user's todos leak into another's feed."""

    def test_other_users_payment_does_not_leak(self) -> None:
        owner = _make_user("isoOwner@t.com")
        me = _make_user("iso-me@t.com")
        other = _make_user("iso-other@t.com")
        ws = _make_workspace(owner, slug="isows")
        event = _make_event(ws)
        # The OTHER user has a pending payment — me has nothing.
        RSVP.objects.create(
            event=event,
            user=other,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PENDING,
            payment_due_amount=Decimal("100.00"),
        )
        client = APIClient()
        client.force_authenticate(me)
        self.assertEqual(client.get(reverse("accounts:me-todo")).json(), [])


class MeTodoDocumentStateTests(TestCase):
    """Stav dokumentu podle posledního nahraného souboru: čekající
    a schválený z dashboardu zmizí, zamítnutý se vrátí jako „doložit
    znovu" i s důvodem, nový upload po zamítnutí ho zase odebere."""

    def setUp(self) -> None:
        self.owner = _make_user("owner@ds.com")
        self.me = _make_user("me@ds.com")
        self.ws = _make_workspace(self.owner, slug="dsws")
        self.event = _make_event(
            self.ws,
            slug="dsev",
            required_documents=[
                {"key": "pojisteni", "label": "Kartička pojištění", "required": True},
            ],
        )
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.me, status=RSVP.STATUS_YES
        )
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def _upload(self, **kw) -> RSVPDocument:
        return RSVPDocument.objects.create(
            rsvp=self.rsvp, key="pojisteni", file="x.pdf", **kw
        )

    def test_missing_doc_has_missing_state(self) -> None:
        items = self.client.get(self.url).json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["doc_state"], "missing")
        self.assertEqual(items[0]["reject_reason"], "")

    def test_pending_doc_drops_off(self) -> None:
        self._upload()
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_verified_doc_drops_off(self) -> None:
        self._upload(verified_at=timezone.now(), verified_by=self.owner)
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_rejected_doc_returns_with_reason(self) -> None:
        self._upload(
            rejected_at=timezone.now(),
            rejected_by=self.owner,
            reject_reason="Nečitelný sken",
        )
        items = self.client.get(self.url).json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "document")
        self.assertEqual(items[0]["doc_key"], "pojisteni")
        self.assertEqual(items[0]["doc_state"], "rejected")
        self.assertEqual(items[0]["reject_reason"], "Nečitelný sken")

    def test_new_upload_after_rejection_drops_off(self) -> None:
        now = timezone.now()
        self._upload(
            uploaded_at=now - timedelta(hours=2),
            rejected_at=now - timedelta(hours=1),
            reject_reason="Nečitelný sken",
        )
        self._upload(uploaded_at=now)
        self.assertEqual(self.client.get(self.url).json(), [])

    def test_older_verified_does_not_hide_newer_rejected(self) -> None:
        now = timezone.now()
        self._upload(uploaded_at=now - timedelta(days=1), verified_at=now)
        self._upload(uploaded_at=now, rejected_at=now, reject_reason="Jiná osoba")
        items = self.client.get(self.url).json()
        self.assertEqual([i["doc_state"] for i in items], ["rejected"])


class MeTodoContractTests(TestCase):
    """Smlouva v dashboardu: podepsat (sent), nebo požádat o nové
    zaslání (rejected / expired). Ostatní stavy čekají na organizátora."""

    def setUp(self) -> None:
        from contracts.models import ContractTemplate, EventContract

        self.owner = _make_user("owner@ct.com")
        self.me = _make_user("me@ct.com")
        self.ws = _make_workspace(self.owner, slug="ctws")
        self.event = _make_event(self.ws, slug="ctev")
        tpl = ContractTemplate.objects.create(
            workspace=self.ws, name="Smlouva", body_html="<p>Text</p>"
        )
        self.ec = EventContract.objects.create(event=self.event, template=tpl)
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.me, status=RSVP.STATUS_YES
        )
        self.client = APIClient()
        self.client.force_authenticate(self.me)
        self.url = reverse("accounts:me-todo")

    def _contract(self, status: str, signing_url: str = ""):
        from contracts.models import RSVPContract

        return RSVPContract.objects.create(
            rsvp=self.rsvp,
            event_contract=self.ec,
            status=status,
            signing_url=signing_url,
        )

    def _contract_items(self) -> list[dict]:
        return [i for i in self.client.get(self.url).json() if i["kind"] == "contract"]

    def test_event_without_contract_has_no_item(self) -> None:
        self.ec.delete()
        self.assertEqual(self._contract_items(), [])

    def test_not_sent_yet_has_no_item(self) -> None:
        self.assertEqual(self._contract_items(), [])

    def test_pending_has_no_item(self) -> None:
        self._contract("pending")
        self.assertEqual(self._contract_items(), [])

    def test_sent_surfaces_with_signing_url(self) -> None:
        self._contract("sent", "https://podpis.example.test/s/abc")
        items = self._contract_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["contract_status"], "sent")
        self.assertEqual(items[0]["signing_url"], "https://podpis.example.test/s/abc")
        self.assertEqual(items[0]["event_slug"], "ctev")

    def test_non_https_signing_url_not_returned(self) -> None:
        self._contract("sent", "javascript:alert(1)")
        items = self._contract_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["signing_url"], "")

    def test_signed_has_no_item(self) -> None:
        self._contract("signed", "https://podpis.example.test/s/abc")
        self.assertEqual(self._contract_items(), [])

    def test_rejected_and_expired_surface_without_url(self) -> None:
        rc = self._contract("rejected", "https://podpis.example.test/s/abc")
        items = self._contract_items()
        self.assertEqual([i["contract_status"] for i in items], ["rejected"])
        self.assertEqual(items[0]["signing_url"], "")
        rc.status = "expired"
        rc.save(update_fields=["status"])
        items = self._contract_items()
        self.assertEqual([i["contract_status"] for i in items], ["expired"])

    def test_organizer_rsvp_skipped(self) -> None:
        self.rsvp.is_organizer = True
        self.rsvp.save(update_fields=["is_organizer"])
        self._contract("sent", "https://podpis.example.test/s/abc")
        self.assertEqual(self._contract_items(), [])

    def test_cancelled_rsvp_skipped(self) -> None:
        self.rsvp.status = RSVP.STATUS_CANCELLED
        self.rsvp.save(update_fields=["status"])
        self._contract("sent", "https://podpis.example.test/s/abc")
        self.assertEqual(self._contract_items(), [])

    def test_other_users_contract_does_not_leak(self) -> None:
        other = _make_user("other@ct.com")
        other_rsvp = RSVP.objects.create(
            event=self.event, user=other, status=RSVP.STATUS_YES
        )
        from contracts.models import RSVPContract

        RSVPContract.objects.create(
            rsvp=other_rsvp,
            event_contract=self.ec,
            status="sent",
            signing_url="https://podpis.example.test/s/other",
        )
        self.assertEqual(self._contract_items(), [])

    def test_order_payment_contract_document(self) -> None:
        self.rsvp.payment_status = RSVP.PAYMENT_PENDING
        self.rsvp.payment_due_amount = Decimal("100.00")
        self.rsvp.save(update_fields=["payment_status", "payment_due_amount"])
        self.event.required_documents = [
            {"key": "pojisteni", "label": "Kartička pojištění", "required": True},
        ]
        self.event.save(update_fields=["required_documents"])
        self._contract("sent", "https://podpis.example.test/s/abc")
        kinds = [i["kind"] for i in self.client.get(self.url).json()]
        self.assertEqual(kinds, ["payment", "contract", "document"])
