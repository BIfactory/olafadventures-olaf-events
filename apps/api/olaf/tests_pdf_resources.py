"""PDF rendering loads only embedded data: URIs (contracts and invoices).

Uses fictitious data only. The rendering tests need WeasyPrint's native
libraries, like the existing invoice PDF tests.
"""
from __future__ import annotations

import base64
import os
import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from accounts.models import User
from contracts.models import ContractTemplate, EventContract, RSVPContract
from contracts.pdf_generator import render_contract_html, render_contract_pdf
from events.invoice_pdf import render_invoice_pdf
from events.models import RSVP, Event, generate_invoice_for_rsvp
from olaf.pdf_resources import BlockedPdfResource, data_uri_only_url_fetcher
from workspaces.models import Workspace, WorkspaceMember

# 1x1 PNG.
PNG_1PX = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
DATA_PNG = f"data:image/png;base64,{PNG_1PX}"
HTML_INJECTION = '<link rel="attachment" href="file:///etc/hostname"><b>x</b>'


def _spy_default_fetcher():
    from weasyprint.urls import default_url_fetcher

    return mock.patch("weasyprint.urls.default_url_fetcher", side_effect=default_url_fetcher)


class DataUriOnlyFetcherTests(SimpleTestCase):
    def test_blocks_every_non_data_resource(self) -> None:
        for url in (
            "file:///etc/hostname",
            "FILE:///etc/hostname",
            " file:///etc/hostname",
            "http://127.0.0.1:9/x.png",
            "https://example.com/logo.png",
            "ftp://example.com/x",
            "//example.com/x.png",
            "/etc/hostname",
            "logo.png",
            "javascript:alert(1)",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(BlockedPdfResource):
                data_uri_only_url_fetcher(url)

    def test_serves_data_uri(self) -> None:
        result = data_uri_only_url_fetcher(DATA_PNG)
        self.assertEqual(result["mime_type"], "image/png")
        self.assertEqual(result["file_obj"].read(), base64.b64decode(PNG_1PX))


class _ContractFixture(TestCase):
    def setUp(self) -> None:
        self.owner = self._user("vlastnik@pdf.example")
        self.participant = self._user("ucastnik@pdf.example")
        self.ws = Workspace.objects.create(slug="pdf-ws", name="Fiktivní spolek")
        WorkspaceMember.objects.create(
            workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER
        )
        starts = timezone.now() + timedelta(days=14)
        self.event = Event.objects.create(
            workspace=self.ws,
            slug="pdf-ev",
            title="Fiktivní akce",
            starts_at=starts,
            ends_at=starts + timedelta(hours=4),
            status=Event.STATUS_PUBLISHED,
        )
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.participant, status=RSVP.STATUS_YES
        )

    def _user(self, email: str) -> User:
        return User.objects.create_user(
            email=email,
            password="alpine-hike-2026",
            first_name="Test",
            last_name="Osoba",
            email_verified=True,
        )

    def _contract(self, body_html: str, name: str = "Smlouva") -> RSVPContract:
        template = ContractTemplate.objects.create(
            workspace=self.ws, name=name, body_html=body_html
        )
        event_contract = EventContract.objects.create(event=self.event, template=template)
        return RSVPContract.objects.create(rsvp=self.rsvp, event_contract=event_contract)


class ContractPdfResourceTests(_ContractFixture):
    def test_contract_pdf_renders_with_placeholders_and_data_image(self) -> None:
        rc = self._contract(
            f"<p>Já, {{{{ucastnik_jmeno}}}}, souhlasím s podmínkami akce {{{{event_titul}}}}.</p>"
            f'<img src="{DATA_PNG}">'
        )
        with _spy_default_fetcher() as fetched:
            pdf = render_contract_pdf(rc)
        self.assertEqual(pdf[:5], b"%PDF-")
        self.assertIn(b"/Image", pdf)
        self.assertEqual([c.args[0][:5] for c in fetched.call_args_list], ["data:"])
        html = render_contract_html(rc)
        self.assertIn("Já, Test Osoba, souhlasím", html)

    def test_contract_pdf_loads_no_local_or_network_resource(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("FIKTIVNI-TAJEMSTVI\n")
        self.addCleanup(os.unlink, fh.name)
        local = f"file://{fh.name}"
        rc = self._contract(
            f'<link rel="attachment" href="{local}">'
            f'<a rel="attachment" href="{local}">příloha</a>'
            f'<img src="{local}"><img src="http://127.0.0.1:9/x.png">'
            '<link rel="stylesheet" href="https://example.com/x.css">'
            '<style>@import url("http://127.0.0.1:9/a.css");'
            f' body {{ background: url("{local}") }}'
            ' @font-face { font-family: X; src: url("http://127.0.0.1:9/f.woff") }</style>'
            f'<object data="{local}"></object><embed src="{local}">'
            f'<img src="{DATA_PNG}">'
        )
        asked = []

        def recording_fetcher(url, *args, **kwargs):
            asked.append(url)
            return data_uri_only_url_fetcher(url, *args, **kwargs)

        with (
            mock.patch("contracts.pdf_generator.data_uri_only_url_fetcher", recording_fetcher),
            _spy_default_fetcher() as fetched,
        ):
            pdf = render_contract_pdf(rc)

        self.assertEqual(pdf[:5], b"%PDF-")
        # The injected resources did reach the fetcher and were refused there.
        self.assertTrue(any(u.startswith("file:") for u in asked))
        self.assertTrue(any(u.startswith("http:") for u in asked))
        # Only data: URIs were actually loaded; nothing was embedded.
        self.assertTrue(fetched.call_args_list)
        for call in fetched.call_args_list:
            self.assertTrue(call.args[0].startswith("data:"))
        self.assertNotIn(b"/EmbeddedFile", pdf)
        self.assertIn(b"/Image", pdf)

    def test_default_fetcher_would_embed_the_local_file(self) -> None:
        """Control: without the restriction, the same markup embeds the file."""
        from weasyprint import HTML

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("FIKTIVNI-TAJEMSTVI\n")
        self.addCleanup(os.unlink, fh.name)
        pdf = HTML(string=f'<link rel="attachment" href="file://{fh.name}"><p>x</p>').write_pdf()
        self.assertIn(b"/EmbeddedFile", pdf)

    def test_wrapper_escapes_template_workspace_and_event_names(self) -> None:
        self.ws.name = f"Spolek {HTML_INJECTION}"
        self.ws.save(update_fields=["name"])
        self.event.title = f"Akce {HTML_INJECTION}"
        self.event.save(update_fields=["title"])
        rc = self._contract("<p>Text smlouvy.</p>", name=f"Smlouva {HTML_INJECTION}")

        html = render_contract_html(rc)

        self.assertNotIn('<link rel="attachment"', html)
        self.assertNotIn("<b>x</b>", html)
        self.assertEqual(html.count("&lt;link rel=&quot;attachment&quot;"), 4)
        self.assertIn("<p>Text smlouvy.</p>", html)
        with _spy_default_fetcher() as fetched:
            pdf = render_contract_pdf(rc)
        self.assertEqual(pdf[:5], b"%PDF-")
        self.assertEqual(fetched.call_args_list, [])
        self.assertNotIn(b"/EmbeddedFile", pdf)


class InvoicePdfResourceTests(TestCase):
    def setUp(self) -> None:
        owner = User.objects.create_user(email="o@faktura.example", password="alpine-hike-2026")
        participant = User.objects.create_user(
            email="p@faktura.example", password="alpine-hike-2026"
        )
        ws = Workspace.objects.create(
            slug="faktura-ws",
            name="Fiktivní spolek",
            payment_iban="CZ65 0800 0000 1920 0014 5399",
            payment_bank_name="ČSOB",
        )
        WorkspaceMember.objects.create(workspace=ws, user=owner, role=WorkspaceMember.ROLE_OWNER)
        starts = timezone.now() + timedelta(days=14)
        event = Event.objects.create(
            workspace=ws,
            slug="faktura-ev",
            title="Fiktivní akce",
            starts_at=starts,
            ends_at=starts + timedelta(hours=4),
            status=Event.STATUS_PUBLISHED,
            price_amount=Decimal("2500.00"),
            price_currency="CZK",
        )
        rsvp = RSVP.objects.create(
            event=event,
            user=participant,
            status=RSVP.STATUS_YES,
            payment_status=RSVP.PAYMENT_PAID,
            payment_due_amount=Decimal("2500.00"),
            variable_symbol="77777",
        )
        self.invoice = generate_invoice_for_rsvp(rsvp)

    def test_invoice_pdf_embeds_qr_code_and_loads_nothing_else(self) -> None:
        with _spy_default_fetcher() as fetched:
            pdf = render_invoice_pdf(self.invoice)

        self.assertEqual(pdf[:5], b"%PDF-")
        self.assertEqual(len(fetched.call_args_list), 1)
        qr = fetched.call_args_list[0].args[0]
        self.assertTrue(qr.startswith("data:image/png;base64,"))
        self.assertEqual(base64.b64decode(qr.split(",", 1)[1])[:8], b"\x89PNG\r\n\x1a\n")
        self.assertIn(b"/Image", pdf)
