"""Úložiště pro soukromé soubory účastníků.

Pouze fiktivní data. Žádná síť: odkazy se podepisují lokálně.
"""
from __future__ import annotations

import base64
import logging
import os
import runpy
import tempfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.apps import apps
from django.conf import settings
from django.core.checks import registry
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import (
    InvalidStorageError,
    StorageHandler,
    default_storage,
)
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.module_loading import import_string
from rest_framework.test import APIClient

from accounts.models import User
from contracts.models import ContractTemplate, EventContract, RSVPContract
from discussions.models import Comment, Topic
from events.models import RSVP, Event, RSVPDocument
from olaf.private_storage import check_private_storage, private_storage
from workspaces.models import Workspace, WorkspaceMember

PRIVATE_FIELDS = (
    ("events", "RSVPDocument", "file"),
    ("contracts", "RSVPContract", "generated_pdf"),
    ("contracts", "RSVPContract", "signed_pdf"),
    ("discussions", "Comment", "image"),
)

PUBLIC_FIELDS = (
    ("events", "Event", "cover"),
    ("events", "EventImage", "image"),
    ("accounts", "User", "avatar"),
    ("workspaces", "Workspace", "logo"),
    ("workspaces", "Workspace", "cover"),
    ("communities", "Community", "cover"),
)

CONTENT = b"%PDF-1.4 fiktivni obsah"


def _field(app_label: str, model_name: str, field_name: str):
    return apps.get_model(app_label, model_name)._meta.get_field(field_name)


class FieldStorageTests(SimpleTestCase):
    def test_private_fields_use_private_storage(self) -> None:
        for spec in PRIVATE_FIELDS:
            with self.subTest(field=spec):
                field = _field(*spec)
                self.assertIs(field._storage_callable, private_storage)
                # Compare configuration, not instances: other tests override
                # STORAGES, which rebuilds the storage handler.
                self.assertEqual(field.storage.base_url, settings.PRIVATE_MEDIA_URL)
                self.assertIsNot(field.storage, default_storage)
                self.assertNotEqual(field.storage.base_url, settings.MEDIA_URL)

    def test_public_fields_keep_default_storage(self) -> None:
        for spec in PUBLIC_FIELDS:
            with self.subTest(field=spec):
                self.assertIs(_field(*spec).storage, default_storage)

    def test_missing_private_entry_does_not_fall_back(self) -> None:
        only_default = StorageHandler(
            {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}}
        )
        with (
            mock.patch("olaf.private_storage.storages", only_default),
            self.assertRaises(InvalidStorageError),
        ):
            private_storage()


class _TempStorageTestCase(TestCase):
    """Veřejné i soukromé soubory míří do dočasných adresářů.

    STORAGES se nepřepisuje, aby modelová pole držela stejnou instanci.
    """

    def setUp(self) -> None:
        public_dir = tempfile.TemporaryDirectory()
        self.addCleanup(public_dir.cleanup)
        private_dir = tempfile.TemporaryDirectory()
        self.addCleanup(private_dir.cleanup)
        self.private_root = os.path.realpath(private_dir.name)

        # Nejdřív MEDIA_ROOT: jeho změna maže cache cest u FileSystemStorage.
        media_override = self.settings(MEDIA_ROOT=public_dir.name)
        media_override.enable()
        self.addCleanup(media_override.disable)

        storage = _field("events", "RSVPDocument", "file").storage
        patcher = mock.patch.dict(
            storage.__dict__,
            {"base_location": self.private_root, "location": self.private_root},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = self._user("owner@soubory.example")
        self.participant = self._user("ucastnik@soubory.example")
        self.outsider = self._user("cizi@soubory.example")
        self.ws = Workspace.objects.create(slug="soubory-ws", name="Soubory")
        WorkspaceMember.objects.create(
            workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER
        )
        starts = timezone.now() + timedelta(days=14)
        self.event = Event.objects.create(
            workspace=self.ws,
            slug="soubory-ev",
            title="Fiktivní akce",
            starts_at=starts,
            ends_at=starts + timedelta(hours=4),
            status=Event.STATUS_PUBLISHED,
            required_documents=[{"key": "liability", "label": "Souhlas", "required": True}],
        )
        self.rsvp = RSVP.objects.create(
            event=self.event, user=self.participant, status=RSVP.STATUS_YES
        )
        self.client = APIClient()

    def _user(self, email: str) -> User:
        return User.objects.create_user(
            email=email,
            password="alpine-hike-2026",
            first_name="Test",
            last_name="Osoba",
            email_verified=True,
        )

    def _event_kwargs(self) -> dict:
        return {"workspace_slug": self.ws.slug, "event_slug": self.event.slug}

    def _topic(self) -> Topic:
        return Topic.objects.create(
            parent_type=Topic.PARENT_WORKSPACE,
            parent_id=self.ws.id,
            title="Téma",
            author=self.owner,
        )

    def _contract(self) -> RSVPContract:
        template = ContractTemplate.objects.create(workspace=self.ws, name="Šablona")
        event_contract = EventContract.objects.create(event=self.event, template=template)
        return RSVPContract.objects.create(rsvp=self.rsvp, event_contract=event_contract)

    def assertStoredPrivately(self, field_file) -> None:
        name = field_file.name
        self.addCleanup(field_file.storage.delete, name)
        private = field_file.storage
        self.assertEqual(private.base_url, settings.PRIVATE_MEDIA_URL)
        self.assertTrue(private.exists(name))
        self.assertTrue(private.path(name).startswith(self.private_root + os.sep))
        self.assertFalse(default_storage.exists(name))


class SavedFileLocationTests(_TempStorageTestCase):
    def test_rsvp_document_is_saved_to_private_storage(self) -> None:
        doc = RSVPDocument.objects.create(
            rsvp=self.rsvp,
            key="liability",
            file=ContentFile(CONTENT, name="souhlas.pdf"),
        )
        self.assertStoredPrivately(doc.file)

    def test_contract_pdfs_are_saved_to_private_storage(self) -> None:
        contract = self._contract()
        contract.generated_pdf.save("navrh.pdf", ContentFile(CONTENT))
        contract.signed_pdf.save("podepsano.pdf", ContentFile(CONTENT))
        self.assertStoredPrivately(contract.generated_pdf)
        self.assertStoredPrivately(contract.signed_pdf)

    def test_comment_attachment_is_saved_to_private_storage(self) -> None:
        comment = Comment.objects.create(
            topic=self._topic(),
            author=self.owner,
            body="x",
            image=ContentFile(CONTENT, name="priloha.pdf"),
        )
        self.assertStoredPrivately(comment.image)


class FileLinkAccessTests(_TempStorageTestCase):
    def assertPrivatePath(self, url: str) -> None:
        self.assertTrue(urlsplit(url).path.startswith("/private-media/"), url)

    def _document(self) -> RSVPDocument:
        return RSVPDocument.objects.create(
            rsvp=self.rsvp,
            key="liability",
            file=ContentFile(CONTENT, name="souhlas.pdf"),
        )

    def test_participant_gets_private_document_link(self) -> None:
        self._document()
        self.client.force_authenticate(self.participant)
        r = self.client.get(reverse("events:rsvp-documents", kwargs=self._event_kwargs()))
        self.assertEqual(r.status_code, 200)
        url = r.json()["uploaded"][0]["url"]
        self.assertTrue(url.startswith("/private-media/"), url)

    def test_organizer_document_list_is_for_organizers_only(self) -> None:
        self._document()
        url = reverse("events:event-documents", kwargs=self._event_kwargs())

        self.assertIn(self.client.get(url).status_code, (401, 403))
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_authenticate(self.owner)
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertPrivatePath(r.json()["documents"][0]["url"])

    def test_contract_links_are_for_organizers_only(self) -> None:
        contract = self._contract()
        contract.generated_pdf.save("navrh.pdf", ContentFile(CONTENT))
        contract.signed_pdf.save("podepsano.pdf", ContentFile(CONTENT))
        url = reverse("contracts:event-rsvp-contracts", kwargs=self._event_kwargs())

        self.assertIn(self.client.get(url).status_code, (401, 403))
        for user in (self.outsider, self.participant):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_authenticate(self.owner)
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        row = r.json()[0]
        self.assertPrivatePath(row["generated_pdf_url"])
        self.assertPrivatePath(row["signed_pdf_url"])

    def test_comment_attachment_link_is_for_wall_members_only(self) -> None:
        topic = self._topic()
        kwargs = {"slug": self.ws.slug, "topic_id": topic.id}
        self.client.force_authenticate(self.owner)
        r = self.client.post(
            reverse("discussions:workspace-topic-comments", kwargs=kwargs),
            {"body": "x", "attachment": ContentFile(CONTENT, name="priloha.pdf")},
            format="multipart",
        )
        self.assertEqual(r.status_code, 201, r.content)
        url = r.json()["attachment_url"]
        self.assertTrue(url.startswith("/private-media/"), url)

        detail = reverse("discussions:workspace-topic-detail", kwargs=kwargs)
        self.client.force_authenticate(self.outsider)
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(detail).status_code, (401, 403))


class ProductionStorageConfigTests(SimpleTestCase):
    """Vyhodnotí olaf.settings_prod v tomto procesu s čistým fiktivním env.

    Modul se spouští přes runpy, takže aktivní nastavení testů se nemění.
    """

    ACCOUNT = "fiktivniucet"

    def _load(self, **overrides: str) -> dict:
        key = base64.b64encode(b"fiktivni-klic-jen-pro-testy-0000").decode()
        env = {
            "AZURE_STORAGE_CONNECTION_STRING": (
                f"DefaultEndpointsProtocol=https;AccountName={self.ACCOUNT};"
                f"AccountKey={key};EndpointSuffix=core.windows.net"
            ),
            "AZURE_STORAGE_ACCOUNT_NAME": self.ACCOUNT,
            "AZURE_STORAGE_CONTAINER_PRIVATE": "private",
            **overrides,
        }
        with mock.patch.dict(os.environ, env, clear=True):
            return runpy.run_module("olaf.settings_prod")

    def _build(self, config: dict):
        return import_string(config["BACKEND"])(**config["OPTIONS"])

    def _private(self, **overrides: str):
        return self._build(self._load(**overrides)["STORAGES"]["private"])

    def _query(self, url: str) -> dict:
        return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}

    def test_private_entry_configuration(self) -> None:
        conf = self._load()["STORAGES"]
        self.assertEqual(
            conf["private"]["BACKEND"], "olaf.private_storage.PrivateAzureStorage"
        )
        private = self._build(conf["private"])
        self.assertEqual(private.azure_container, "private")
        self.assertEqual(private.expiration_secs, 600)
        self.assertIs(private.overwrite_files, False)
        self.assertEqual(private.cache_control, "private, no-store")

        public = self._build(conf["default"])
        self.assertEqual(public.azure_container, "media")
        self.assertIsNone(public.expiration_secs)

    def test_private_link_is_signed_read_only_and_time_limited(self) -> None:
        private = self._private()
        before = datetime.now(UTC)
        url = private.url("events/rsvp-docs/fiktivni.pdf")
        after = datetime.now(UTC)

        parts = urlsplit(url)
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.netloc, f"{self.ACCOUNT}.blob.core.windows.net")
        self.assertEqual(parts.path, "/private/events/rsvp-docs/fiktivni.pdf")
        query = self._query(url)
        self.assertEqual(query["sp"], "r")
        self.assertEqual(query["sr"], "b")
        self.assertTrue(query["sig"])
        expires = datetime.fromisoformat(query["se"].replace("Z", "+00:00"))
        # `se` má přesnost na celé sekundy.
        self.assertGreaterEqual(expires, before + timedelta(seconds=595))
        self.assertLessEqual(expires, after + timedelta(seconds=605))

    def test_expiration_bounds_are_accepted(self) -> None:
        for value in ("1", "600"):
            with self.subTest(value=value):
                private = self._private(AZURE_PRIVATE_URL_EXPIRATION_SECS=value)
                self.assertEqual(private.expiration_secs, int(value))

    def test_invalid_configuration_is_rejected(self) -> None:
        cases = (
            {"AZURE_STORAGE_CONTAINER_PRIVATE": ""},
            {"AZURE_STORAGE_CONTAINER_PRIVATE": " MEDIA "},
            {"AZURE_PRIVATE_URL_EXPIRATION_SECS": "0"},
            {"AZURE_PRIVATE_URL_EXPIRATION_SECS": "601"},
            {"AZURE_PRIVATE_URL_EXPIRATION_SECS": "3600"},
        )
        for overrides in cases:
            with self.subTest(**overrides), self.assertRaises(ImproperlyConfigured):
                self._load(**overrides)

    def test_link_lifetime_cannot_be_extended(self) -> None:
        private = self._private()
        for expire in (0, 601):
            with self.subTest(expire=expire), self.assertRaises(ValueError):
                private.url("fiktivni.pdf", expire=expire)

    def test_extra_link_parameters_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._private().url("fiktivni.pdf", parameters={"cache_control": "public"})

    def test_storage_rejects_expiration_above_limit(self) -> None:
        conf = self._load()["STORAGES"]["private"]
        options = {**conf["OPTIONS"], "expiration_secs": 601}
        with self.assertRaises(ImproperlyConfigured):
            import_string(conf["BACKEND"])(**options)

    def test_boolean_expiration_is_rejected(self) -> None:
        conf = self._load()["STORAGES"]["private"]
        options = {**conf["OPTIONS"], "expiration_secs": True}
        with self.assertRaises(ImproperlyConfigured):
            import_string(conf["BACKEND"])(**options)

    def test_private_storage_ignores_custom_domain(self) -> None:
        self.assertIsNone(self._private().custom_domain)

    def test_write_mode_still_gives_read_only_link(self) -> None:
        url = self._private().url("fiktivni.pdf", mode="w")
        self.assertEqual(self._query(url)["sp"], "r")

    def test_link_signing_emits_no_signed_url_in_logs(self) -> None:
        # Signing is local; this guards against SDK or app logging of the link.
        records: list[str] = []

        class _Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())

        handler = _Collect(level=logging.DEBUG)
        root = logging.getLogger()
        azure = logging.getLogger("azure")
        previous = (root.level, azure.level, azure.propagate)
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        # Záměrně upovídanější než v produkci.
        azure.setLevel(logging.DEBUG)
        azure.propagate = True
        try:
            private = self._private()
            for name in ("a.pdf", "b.pdf", "c.png"):
                private.url(name)
            logging.getLogger("azure.kontrola").debug("kontrolni zaznam")
        finally:
            root.removeHandler(handler)
            root.setLevel(previous[0])
            azure.setLevel(previous[1])
            azure.propagate = previous[2]

        self.assertIn("kontrolni zaznam", records)
        self.assertFalse([m for m in records if "sig=" in m])

    def test_azure_logger_level_in_production(self) -> None:
        self.assertEqual(self._load()["LOGGING"]["loggers"]["azure"]["level"], "WARNING")


class PrivateStorageStartupCheckTests(SimpleTestCase):
    """Kontrola konfigurace, kterou spouští `migrate` při startu kontejneru."""

    def _run(self, config: dict) -> list:
        fake = SimpleNamespace(
            PRIVATE_STORAGE_REQUIRE_AZURE=config.get("PRIVATE_STORAGE_REQUIRE_AZURE", False),
            STORAGES=config["STORAGES"],
        )
        with mock.patch("olaf.private_storage.settings", fake):
            return check_private_storage()

    def _load(self, **env: str) -> dict:
        with mock.patch.dict(os.environ, env, clear=True):
            return runpy.run_module("olaf.settings_prod")

    def test_production_without_azure_fails(self) -> None:
        errors = self._run(self._load())
        self.assertEqual([e.id for e in errors], ["olaf.E001"])

    def test_production_with_azure_passes(self) -> None:
        key = base64.b64encode(b"fiktivni-klic-jen-pro-testy-0000").decode()
        config = self._load(
            AZURE_STORAGE_CONNECTION_STRING=(
                "DefaultEndpointsProtocol=https;AccountName=fiktivniucet;"
                f"AccountKey={key};EndpointSuffix=core.windows.net"
            ),
            AZURE_STORAGE_ACCOUNT_NAME="fiktivniucet",
            AZURE_STORAGE_CONTAINER_PRIVATE="private",
        )
        self.assertEqual(self._run(config), [])

    def test_local_development_is_not_affected(self) -> None:
        self.assertEqual(check_private_storage(), [])

    def test_check_is_registered_but_not_for_collectstatic(self) -> None:
        self.assertIn(check_private_storage, registry.registry.get_checks())
        self.assertIn("olaf_storage", check_private_storage.tags)
        self.assertNotIn("staticfiles", check_private_storage.tags)
