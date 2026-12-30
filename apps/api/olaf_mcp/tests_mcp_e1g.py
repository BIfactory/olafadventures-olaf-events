"""MCP-E1g: technický základ AI horského průvodce (PRD C1-C5). Jen fiktivní data."""
from __future__ import annotations

import json

from django.test import Client

from events.models import Event
from olaf_mcp import guide
from olaf_mcp.events_tools import NOT_FOUND_MESSAGE
from olaf_mcp.models import McpConfirmation
from olaf_mcp.tests_mcp_e1d import make_skill
from olaf_mcp.tests_mcp_e1e import WriteBase

DAYS_BLOCK = {
    "id": "org-days", "type": "days",
    "payload": {"title": "Program", "days": [
        {"title": "Výstup na fiktivní vrchol", "route": "Chata - vrchol", "ascent": "850 m",
         "distance": "12 km", "body": "Dlouhý interní text pořadatele"},
    ]},
}
PRACTICAL_BLOCK = {"id": "org-practical", "type": "practical", "payload": {"gear": "Pevná obuv, pláštěnka"}}
MAP_BLOCK = {"id": "org-map", "type": "map", "payload": {"title": "Trasa", "map_url": "https://mapy.cz/s/fiktivni"}}


class GuideBase(WriteBase):
    def setUp(self):
        super().setUp()
        Event.objects.filter(pk=self.event.pk).update(blocks=[DAYS_BLOCK, PRACTICAL_BLOCK, MAP_BLOCK])
        self.event.refresh_from_db()


class GuideSkillTests(GuideBase):
    """C1, C4, C5: skilly průvodce přes správu skillů z E1d, vždy s upozorněním."""

    def test_guide_skill_delivered_with_disclaimer(self):
        make_skill("mountain-guide-zaklad", for_all=True, content="Fiktivní návod průvodce")
        prompt = self.rpc("prompts/get", self.token_for(self.member), {"name": "mountain-guide-zaklad"}).json()
        text = prompt["result"]["messages"][0]["content"]["text"]
        self.assertTrue(text.startswith(guide.DISCLAIMER))
        self.assertIn("Fiktivní návod průvodce", text)
        tool = self.ok(self.member, "get_skill", {"code": "mountain-guide-zaklad"})
        self.assertTrue(tool["content"].startswith(guide.DISCLAIMER))

    def test_other_skills_unchanged(self):
        make_skill("publikace-akci", for_all=True, content="Fiktivní jiný skill")
        tool = self.ok(self.member, "get_skill", {"code": "publikace-akci"})
        self.assertEqual(tool["content"], "Fiktivní jiný skill")

    def test_extended_guide_skill_only_for_organizers(self):
        make_skill("mountain-guide-rozsireny", roles=["organizer"], content="Fiktivní rozšířený")
        self.assertIn("mountain-guide-rozsireny", {s["code"] for s in self.ok(self.owner, "list_skills")["skills"]})
        from olaf_mcp.tests_mcp_e1c import make_user

        nobody = make_user("bez.akci@example.invalid")
        self.assertNotIn("mountain-guide-rozsireny", {s["code"] for s in self.ok(nobody, "list_skills")["skills"]})
        self.assertNotIn("mountain-guide-rozsireny", {s["code"] for s in self.ok(self.participant, "list_skills")["skills"]})


class GuideContextTests(GuideBase):
    """C2: podklady akce; o účastnících jen souhrnné počty a jen pořadateli."""

    def test_organizer_context(self):
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        self.assertEqual(data["disclaimer"], guide.DISCLAIMER)
        self.assertEqual(data["route"]["days"][0]["ascent"], "850 m")
        self.assertEqual(data["route"]["map_urls"], ["https://mapy.cz/s/fiktivni"])
        self.assertTrue(data["gear"]["notes_present"])
        self.assertTrue(data["withheld"])
        self.assertEqual([s["type"] for s in data["sections"]], ["days", "practical", "map"])
        self.assertIn("by_status", data["participants"])
        self.assertNotIn("Dlouhý interní text", json.dumps(data, ensure_ascii=False))
        self.assert_no_personal_data(data)

    def test_participant_gets_no_participant_data(self):
        data = self.ok(self.participant, "get_event_guide_context", {"event_id": self.event.public_id})
        self.assertIsNone(data["participants"])
        self.assertEqual(data["event"]["my_roles"], ["participant"])
        self.assert_no_personal_data(data)

    def test_unrelated_users_denied(self):
        for user in (self.outsider, self.member, self.removed_admin):
            self.denied(user, "get_event_guide_context", {"event_id": self.event.public_id})
        self.denied(self.participant, "get_event_guide_context", {"event_id": self.draft.public_id})
        self.denied(self.owner, "get_event_guide_context", {"event_id": self.foreign.public_id})

    def test_private_gear_list_not_exposed(self):
        from gear.models import GearItem, GearList, GearListItem

        for visibility, name in ((GearList.VISIBILITY_PRIVATE, "Soukromý"), (GearList.VISIBILITY_PUBLIC, "Veřejný")):
            gear_list = GearList.objects.create(user=self.owner, name=f"{name} seznam", slug=f"seznam-{visibility}", visibility=visibility)
            item = GearItem.objects.create(user=self.owner, name=f"{name} cepín")
            GearListItem.objects.create(gear_list=gear_list, item=item, quantity=1)
        blocks = [*self.event.blocks] + [
            {"id": f"g-{v}", "type": "gear", "payload": {"list_slug": f"seznam-{v}"}}
            for v in (GearList.VISIBILITY_PRIVATE, GearList.VISIBILITY_PUBLIC)
        ]
        Event.objects.filter(pk=self.event.pk).update(blocks=blocks)
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        text = json.dumps(data["gear"], ensure_ascii=False)
        self.assertIn("Veřejný cepín", text)
        self.assertNotIn("Soukromý", text)

    def test_contact_data_in_texts_redacted(self):
        blocks = [{**PRACTICAL_BLOCK, "payload": {"gear": "Volejte fiktivni@example.invalid nebo +420 777 123 456"}}]
        Event.objects.filter(pk=self.event.pk).update(blocks=blocks)
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("fiktivni@example.invalid", text)
        self.assertNotIn("777 123 456", text)


class ApplySuggestionTests(GuideBase):
    """C3: zápis doporučení jen po náhledu a schválení člověkem v OLAF."""

    auto_approve = False
    GEAR = {"kind": "gear", "items": ["Čelovka", "Fiktivní lékárnička"]}

    def args(self, event=None, **extra):
        return {"event_id": (event or self.event).public_id, **self.GEAR, **extra}

    def test_preview_then_human_approval(self):
        preview = self.wok(self.owner, "apply_guide_suggestion", self.args())
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["disclaimer"], guide.DISCLAIMER)
        self.assertIn("- Čelovka", preview["preview"]["content_text"])
        self.assertEqual(len(self.reload(self.event).blocks), 3)
        # Bez schválení člověkem se nic nezapíše.
        pending = self.write(self.owner, "apply_guide_suggestion", self.args(confirmation=preview["confirmation"]))
        self.assertTrue(pending["result"]["isError"])
        page = self.approval_page(self.owner, preview)
        self.assertContains(page, guide.DISCLAIMER)
        self.assertEqual(self.approve(self.owner, preview).status_code, 200)
        done = self.wok(self.owner, "apply_guide_suggestion", self.args(confirmation=preview["confirmation"]))
        self.assertEqual((done["status"], done["section_id"]), ("done", "guide-gear"))
        blocks = self.reload(self.event).blocks
        self.assertEqual([b["id"] for b in blocks], ["org-days", "org-practical", "org-map", "guide-gear"])
        self.assertEqual(blocks[-1]["payload"]["body"], "- Čelovka\n- Fiktivní lékárnička")

    def test_draft_also_needs_confirmation(self):
        preview = self.wok(self.owner, "apply_guide_suggestion", self.args(self.draft))
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(self.reload(self.draft).blocks, [])

    def approve_and_apply(self, args):
        preview = self.wok(self.owner, "apply_guide_suggestion", args)
        self.approve(self.owner, preview)
        return self.wok(self.owner, "apply_guide_suggestion", {**args, "confirmation": preview["confirmation"]})

    def test_replaces_only_previous_guide_suggestion(self):
        self.approve_and_apply(self.args())
        self.approve_and_apply(self.args(items=["Jen cepín"]))
        plan = {"event_id": self.event.public_id, "kind": "plan",
                "days": [{"title": "Fiktivní den", "ascent": "600 m"}]}
        self.approve_and_apply(plan)
        blocks = self.reload(self.event).blocks
        self.assertEqual([b["id"] for b in blocks], ["org-days", "org-practical", "org-map", "guide-gear", "guide-plan"])
        self.assertEqual(blocks[3]["payload"]["body"], "- Jen cepín")
        self.assertEqual(blocks[0], DAYS_BLOCK)  # sekce pořadatele beze změny

    def test_tampered_or_stale_confirmation(self):
        preview = self.wok(self.owner, "apply_guide_suggestion", self.args())
        self.approve(self.owner, preview)
        text = self.wfail(self.owner, "apply_guide_suggestion", self.args(items=["Jiný"], confirmation=preview["confirmation"]))
        self.assertNotIn("Hotovo", text)
        event = self.reload(self.event)
        event.title = "Změněno mezitím"
        event.save()  # úprava v aplikaci mění otisk stavu
        self.wfail(self.owner, "apply_guide_suggestion", self.args(confirmation=preview["confirmation"]))
        self.assertEqual(len(self.reload(self.event).blocks), 3)

    def test_validation(self):
        for extra in ({"kind": "plan"}, {"kind": "gear", "items": None}, {"kind": "risks", "days": [{"title": "x"}]},
                      {"kind": "gear", "items": ["   "]}):
            args = {k: v for k, v in self.args(**extra).items() if v is not None}
            self.wfail(self.owner, "apply_guide_suggestion", args)
        self.assertIn("Neplatný vstup", self.wfail(self.owner, "apply_guide_suggestion", self.args(kind="weather")))
        self.assertFalse(McpConfirmation.objects.exists())

    def test_unauthorized_and_closed(self):
        for user in (self.member, self.participant, self.outsider, self.removed_admin):
            self.assertEqual(self.wfail(user, "apply_guide_suggestion", self.args()), NOT_FOUND_MESSAGE)
        Event.objects.filter(pk=self.event.pk).update(status=Event.STATUS_CANCELLED)
        self.assertIn("Zrušenou", self.wfail(self.owner, "apply_guide_suggestion", self.args()))

    def test_requires_write_scope(self):
        body = self.call(self.owner, "apply_guide_suggestion", self.args())
        self.assertTrue(body.get("error") or body["result"]["isError"])

    def approval_page(self, user, preview):
        from urllib.parse import urlsplit

        browser = Client()
        browser.force_login(user)
        return browser.get(urlsplit(preview["approval_url"]).path)


class StravaExclusionTests(GuideBase):
    def test_guide_module_does_not_use_strava(self):
        import inspect

        source = inspect.getsource(guide)
        self.assertNotRegex(source, r"(?im)^\s*(from|import)\s+\S*(strava|training)")


class GuideReviewFollowUpTests(GuideBase):
    """Případy z bezpečnostní a QA revize."""

    auto_approve = False

    def preview(self, args):
        return self.wok(self.owner, "apply_guide_suggestion", args)

    def test_organizer_block_with_same_id_not_overwritten(self):
        own = {"id": "guide-gear", "type": "faq", "payload": {"title": "Vlastní", "items": [{"question": "Q", "answer": "A"}]}}
        Event.objects.filter(pk=self.event.pk).update(blocks=[own])
        text = self.wfail(self.owner, "apply_guide_suggestion", {"event_id": self.event.public_id, "kind": "gear", "items": ["X"]})
        self.assertIn("nepřepíše", text)
        self.assertEqual(self.reload(self.event).blocks, [own])
        self.assertFalse(McpConfirmation.objects.exists())

    def test_replacement_preview_shows_previous_content(self):
        old = {"id": "guide-gear", "type": "prose", "payload": {"heading": "Doporučené vybavení", "body": "- Starý stan"}}
        Event.objects.filter(pk=self.event.pk).update(blocks=[old])
        data = self.preview({"event_id": self.event.public_id, "kind": "gear", "items": ["Nový stan"]})
        self.assertEqual(data["preview"]["previous_text"], "- Starý stan")
        self.assertTrue(any("nahradí" in e for e in data["preview"]["effects"]))
        browser = Client()
        browser.force_login(self.owner)
        from urllib.parse import urlsplit

        page = browser.get(urlsplit(data["approval_url"]).path)
        self.assertContains(page, "Starý stan")

    def test_items_normalized_to_single_lines(self):
        data = self.preview({"event_id": self.event.public_id, "kind": "risks", "items": ["- Bouřka\n\nodpoledne", "* Kluzký terén"]})
        self.assertEqual(data["preview"]["content_text"], "- Bouřka odpoledne\n- Kluzký terén")

    def test_blank_day_title_rejected(self):
        text = self.wfail(self.owner, "apply_guide_suggestion", {"event_id": self.event.public_id, "kind": "plan", "days": [{"title": "   "}]})
        self.assertIn("název", text)

    def test_participant_data_minimized(self):
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        self.assertEqual(set(data["participants"]), {"total", "by_status"})

    def test_cancelled_registration_denied(self):
        self.denied(self.cancelled_user, "get_event_guide_context", {"event_id": self.event.public_id})

    def test_completed_event_refused(self):
        Event.objects.filter(pk=self.event.pk).update(status=Event.STATUS_COMPLETED)
        self.assertIn("ukončenou", self.wfail(self.owner, "apply_guide_suggestion", {"event_id": self.event.public_id, "kind": "gear", "items": ["X"]}))

    def test_audit_recorded_without_content(self):
        from olaf_mcp.models import McpAuditEvent

        self.preview({"event_id": self.event.public_id, "kind": "gear", "items": ["Fiktivní auditovaná položka"]})
        entries = McpAuditEvent.objects.filter(tool="apply_guide_suggestion")
        self.assertTrue(entries.exists())
        self.assertNotIn("Fiktivní auditovaná položka", json.dumps(list(entries.values()), default=str, ensure_ascii=False))

    def test_other_tools_approval_page_has_no_guide_section(self):
        data = self.wok(self.owner, "add_section", {"event_id": self.event.public_id, "section_type": "prose", "content": {"body": "x"}})
        browser = Client()
        browser.force_login(self.owner)
        from urllib.parse import urlsplit

        page = browser.get(urlsplit(data["approval_url"]).path)
        self.assertNotContains(page, "Doporučení AI průvodce")


class GuideFreeTextMinimizationTests(GuideBase):
    """Volné texty od uživatelů se externímu klientovi nevydávají (jen měřené hodnoty)."""

    def test_free_texts_withheld(self):
        blocks = [
            {"id": "d", "type": "days", "payload": {"title": "Plán u Nováků", "days": [
                {"label": "Den Jany", "title": "Výstup s Petrem", "route": "Od chalupy Dvořákových",
                 "time": "Sraz u Nováků 8:00", "distance": "12 km", "ascent": "cca 850 m", "descent": "Petr ví",
                 "map_url": "https://fiktivni.example/osobni?jmeno=Jana"},
            ]}},
            {"id": "p", "type": "practical", "payload": {"title": "Praktické", "gear": "Jana Nováková veze lano"}},
            {"id": "x", "type": "prose", "payload": {"heading": "Pro rodinu Dvořákových", "body": "Interní"}},
        ]
        Event.objects.filter(pk=self.event.pk).update(blocks=blocks)
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        text = json.dumps(data, ensure_ascii=False)
        for marker in ("Nováků", "Nováková", "Jany", "Jana", "Petr", "Dvořákových", "Interní", "fiktivni.example"):
            self.assertNotIn(marker, text)
        day = data["route"]["days"][0]
        self.assertEqual((day["distance"], day["ascent"], day["time"], day["descent"]), ("12 km", "cca 850 m", "", ""))
        self.assertIsNone(day["map_url"])
        self.assertEqual(data["sections"][2], {"type": "prose", "from_guide": False})
        self.assertTrue(data["gear"]["notes_present"])

    def test_unlisted_gear_list_withheld(self):
        from gear.models import GearItem, GearList, GearListItem

        gear_list = GearList.objects.create(user=self.owner, name="Nelistovaný", slug="nelistovany", visibility=GearList.VISIBILITY_UNLISTED)
        GearListItem.objects.create(gear_list=gear_list, item=GearItem.objects.create(user=self.owner, name="Skrytý batoh"), quantity=1)
        Event.objects.filter(pk=self.event.pk).update(blocks=[{"id": "g", "type": "gear", "payload": {"list_slug": "nelistovany"}}])
        data = self.ok(self.owner, "get_event_guide_context", {"event_id": self.event.public_id})
        self.assertNotIn("Skrytý batoh", json.dumps(data, ensure_ascii=False))


class GuideResidualLeakTests(GuideBase):
    def test_measure_rejects_long_numbers(self):
        from olaf_mcp.guide import _measure

        self.assertEqual(_measure("1 250 m"), "1 250 m")
        self.assertEqual(_measure("3:30 h"), "3:30 h")
        self.assertEqual(_measure("777 123 456"), "")
        self.assertEqual(_measure("850101/1234"), "")

    def test_map_url_stripped_to_location(self):
        from olaf_mcp.guide import _map_url

        self.assertEqual(
            _map_url("https://mapy.cz/turisticka?x=18.5&y=49.5&z=13&q=Jana%20Nov%C3%A1kov%C3%A1#frag"),
            "https://mapy.cz/turisticka?x=18.5&y=49.5&z=13",
        )
        self.assertEqual(_map_url("https://www.google.com/maps/place/X?q=Jana"), "https://www.google.com/maps/place/X")
        for bad in ("https://xgoogle.com/maps/x", "https://goo.gl/abc", "https://user:heslo@mapy.cz/x",
                    "javascript:alert(1)", "https://fiktivni.example/maps"):
            self.assertIsNone(_map_url(bad), bad)
