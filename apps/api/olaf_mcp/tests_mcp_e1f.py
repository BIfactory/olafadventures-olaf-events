"""MCP-E1f: jednoduchá tvorba akce přes MCP (B7) a viditelnost odkazu. Fiktivní data."""
from __future__ import annotations

from events.models import Event
from olaf_mcp.tests_mcp_e1e import STARTS, WriteBase

MAP = "https://mapy.cz/s/fiktivni-trasa"


class SimpleCreateViaMcpTests(WriteBase):
    def test_simple_event_with_landing(self):
        data = self.wok(self.owner, "create_event", {
            "title": "Výlet přes MCP", "starts_at": STARTS, "location": "Fiktivní hora",
            "map_url": MAP, "description": "Krátký popis.",
        })
        event = Event.objects.get(public_id=data["event"]["id"])
        self.assertEqual(event.status, Event.STATUS_DRAFT)  # zveřejnění jen s potvrzením
        self.assertEqual([b["type"] for b in event.blocks], ["hero", "map"])
        self.assertEqual(event.location_url, MAP)
        self.assertGreater(event.ends_at, event.starts_at)  # konec nepovinný
        self.assertNotIn(MAP, str(data))  # výstup jen bezpečný souhrn

    def test_same_service_as_web(self):
        from unittest import mock

        from events import simple

        with mock.patch.object(simple, "event_payload", wraps=simple.event_payload) as spy:
            self.wok(self.member, "create_event", {"title": "Sdílená služba", "starts_at": STARTS})
        self.assertEqual(spy.call_count, 1)

    def test_invalid_map_url_rejected(self):
        text = self.wfail(self.owner, "create_event", {"title": "X", "starts_at": STARTS, "map_url": "javascript:x"})
        self.assertIn("Neplatný vstup", text)
        self.assertFalse(Event.objects.filter(title="X").exists())


class ShareLinkVisibilityTests(WriteBase):
    def test_invite_only_event_gets_no_link(self):
        Event.objects.filter(pk=self.event.pk).update(visibility=Event.VISIBILITY_INVITE_ONLY)
        text = self.wfail(self.owner, "share_event", {"event_id": self.event.public_id})
        self.assertIn("jen pro pozvané", text)
