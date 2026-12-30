"""MCP-E1e: skutečný souběh zápisů na PostgreSQL (vlákna, skutečné commity).

TransactionTestCase: každé vlákno má vlastní databázové spojení, transakce
se opravdu commitují. Ověřuje jednorázovost potvrzení, výhru jen jednoho
ze dvou schválených potvrzení, uzavření okna mezi kontrolou oprávnění
a zápisem a nepřítomnost ztracených úprav. Jen fiktivní data.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from audit.models import AuditLog
from events.models import Event
from olaf_mcp.confirmations import STALE_MESSAGE
from olaf_mcp.events_tools import NOT_FOUND_MESSAGE
from olaf_mcp.models import McpConfirmation
from olaf_mcp.tests_mcp_e1a import LOOPBACK_CB, set_token_value
from olaf_mcp.tests_mcp_e1c import make_event, make_user
from workspaces.models import Workspace, WorkspaceMember

THREADS = 4


@override_settings(MCP_ENABLED=True)
@skipUnlessDBFeature("has_select_for_update")
class ConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.owner = make_user("souber.vlastnik@example.invalid")
        self.admin = make_user("souber.spravce@example.invalid")
        self.ws = Workspace.objects.create(slug="souber-komunita", name="Souběh")
        WorkspaceMember.objects.create(workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER)
        self.admin_membership = WorkspaceMember.objects.create(
            workspace=self.ws, user=self.admin, role=WorkspaceMember.ROLE_ADMIN
        )
        self.event = make_event(self.ws, "souber-akce")
        self.draft = make_event(self.ws, "souber-koncept", status=Event.STATUS_DRAFT)
        self.tokens = {}

    # --- pomocné ------------------------------------------------------------
    def token(self, user):
        if user.pk not in self.tokens:
            app = Application.objects.create(
                name="Souběh klient",
                client_type=Application.CLIENT_PUBLIC,
                authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
                redirect_uris=LOOPBACK_CB,
            )
            raw = secrets.token_urlsafe(32)
            token = AccessToken(
                user=user, application=app, scope="events:read events:write",
                expires=timezone.now() + timedelta(hours=1), resource=[settings.MCP_RESOURCE_URL],
            )
            set_token_value(token, raw)
            token.save()
            self.tokens[user.pk] = raw
        return self.tokens[user.pk]

    def call(self, user, tool, args):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": tool, "arguments": args}}
        response = Client().post(
            "/mcp", json.dumps(message), content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            HTTP_AUTHORIZATION=f"Bearer {self.token(user)}",
        )
        return response.json()["result"]

    def approved_preview(self, user, tool, args):
        result = self.call(user, tool, args)
        assert not result["isError"], result
        preview = result["structuredContent"]
        browser = Client()
        browser.force_login(user)
        path = preview["approval_url"].split("://", 1)[1].split("/", 1)[1]
        self.assertEqual(browser.post("/" + path, {"decision": "approve"}).status_code, 200)
        return {**args, "confirmation": preview["confirmation"]}

    def run_parallel(self, jobs):
        """Spustí úlohy současně (bariéra) ve vláknech s vlastním DB spojením."""
        barrier = threading.Barrier(len(jobs))
        results: list = [None] * len(jobs)

        def worker(index, job):
            try:
                barrier.wait()
                results[index] = job()
            except Exception as exc:  # pragma: no cover - vypíše se v asserci
                results[index] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i, job)) for i, job in enumerate(jobs)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        for result in results:
            self.assertNotIsInstance(result, Exception, result)
        return results

    # --- testy ----------------------------------------------------------------
    def test_same_confirmation_in_parallel_executes_once(self):
        args = self.approved_preview(self.owner, "cancel_event", {"event_id": self.event.public_id})
        results = self.run_parallel([lambda: self.call(self.owner, "cancel_event", args)] * THREADS)
        self.assertEqual(sum(not r["isError"] for r in results), 1, results)
        self.assertEqual(
            AuditLog.objects.filter(action=AuditLog.ACTION_EVENT_CANCEL, target_id=self.event.pk).count(), 1
        )
        self.assertEqual(Event.objects.get(pk=self.event.pk).status, Event.STATUS_CANCELLED)

    def test_two_approved_changes_in_parallel_only_one_wins(self):
        first = self.approved_preview(self.owner, "update_event", {"event_id": self.event.public_id, "title": "Varianta A"})
        second = self.approved_preview(self.admin, "update_event", {"event_id": self.event.public_id, "title": "Varianta B"})
        results = self.run_parallel([
            lambda: self.call(self.owner, "update_event", first),
            lambda: self.call(self.admin, "update_event", second),
        ])
        winners = [r for r in results if not r["isError"]]
        losers = [r for r in results if r["isError"]]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(losers[0]["content"][0]["text"], STALE_MESSAGE)
        self.assertEqual(Event.objects.get(pk=self.event.pk).title, winners[0]["structuredContent"]["event"]["title"])
        self.assertEqual(McpConfirmation.objects.filter(used_at__isnull=True).count(), 0)

    def test_permission_revoked_during_confirmation_blocks_write(self):
        """Odebrání oprávnění rozpracované v jiné transakci: zápis na něj počká a neprovede se."""
        args = self.approved_preview(self.admin, "update_event", {"event_id": self.event.public_id, "title": "Po odebrání"})
        revoking = threading.Event()
        outcome = {}

        def revoke():
            try:
                with transaction.atomic():
                    WorkspaceMember.objects.filter(pk=self.admin_membership.pk).update(
                        status=WorkspaceMember.STATUS_REMOVED
                    )
                    revoking.set()
                    time.sleep(1.5)  # zápis přes MCP mezitím běží a musí čekat
            finally:
                connection.close()

        def confirm():
            try:
                revoking.wait(10)
                started = time.monotonic()
                outcome["result"] = self.call(self.admin, "update_event", args)
                outcome["waited"] = time.monotonic() - started
            finally:
                connection.close()

        threads = [threading.Thread(target=revoke), threading.Thread(target=confirm)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertTrue(outcome["result"]["isError"], outcome)
        self.assertEqual(outcome["result"]["content"][0]["text"], NOT_FOUND_MESSAGE)
        self.assertGreater(outcome["waited"], 1.0)  # čekal na zámek, nečetl starý stav
        self.assertEqual(Event.objects.get(pk=self.event.pk).title, "Akce souber-akce")

    def test_parallel_draft_sections_are_not_lost(self):
        def add(number):
            return lambda: self.call(self.owner, "add_section", {
                "event_id": self.draft.public_id, "section_type": "prose",
                "content": {"heading": f"Sekce {number}", "body": "Fiktivní"},
            })

        results = self.run_parallel([add(i) for i in range(THREADS)])
        self.assertTrue(all(not r["isError"] for r in results), results)
        blocks = Event.objects.get(pk=self.draft.pk).blocks
        self.assertEqual(sorted(b["payload"]["heading"] for b in blocks), [f"Sekce {i}" for i in range(THREADS)])

    def test_write_waits_for_lock_held_by_other_transaction(self):
        """Deterministicky: jiná transakce drží zámek akce a mění ji; zápis přes MCP čeká a pak zjistí změnu."""
        args = self.approved_preview(self.owner, "update_event", {"event_id": self.event.public_id, "title": "Čekající"})
        locked = threading.Event()
        outcome = {}

        def holder():
            try:
                with transaction.atomic():
                    event = Event.objects.select_for_update().get(pk=self.event.pk)
                    locked.set()
                    time.sleep(1.5)
                    event.visibility = Event.VISIBILITY_INVITE_ONLY
                    event.save()
            finally:
                connection.close()

        def confirm():
            try:
                locked.wait(10)
                started = time.monotonic()
                outcome["result"] = self.call(self.owner, "update_event", args)
                outcome["waited"] = time.monotonic() - started
            finally:
                connection.close()

        threads = [threading.Thread(target=holder), threading.Thread(target=confirm)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertGreater(outcome["waited"], 1.0)
        self.assertEqual(outcome["result"]["content"][0]["text"], STALE_MESSAGE)
        event = Event.objects.get(pk=self.event.pk)
        self.assertEqual((event.title, event.visibility), ("Akce souber-akce", Event.VISIBILITY_INVITE_ONLY))
