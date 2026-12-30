"""Etapa MCP-E1e: zápisové nástroje OLAF Events (A5).

Testuje oprávnění ke konkrétnímu objektu, scope, potvrzovací mechanismus
(časové omezení, jednorázovost, vazba na uživatele, klienta, operaci,
argumenty a stav), změny mezi náhledem a potvrzením a únik osobních údajů.
Jen fiktivní uživatelé a data.
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.core import mail
from django.test import Client
from django.utils import timezone

from audit.models import AuditLog
from events.models import RSVP, Event
from olaf_mcp import tools as mcp_tools
from olaf_mcp.confirmations import INVALID_MESSAGE, PENDING_MESSAGE, STALE_MESSAGE
from olaf_mcp.events_tools import NOT_FOUND_MESSAGE
from olaf_mcp.events_write_tools import COMMUNITY_NOT_FOUND
from olaf_mcp.models import McpAuditEvent, McpConfirmation
from olaf_mcp.tests_mcp_e1c import EventsToolsBase, make_user
from workspaces.models import Workspace, WorkspaceMember

WRITE = "events:write"
# Data odvozená od dnešního dne, aby testy časem nezastaraly.
_DAY = (timezone.now() + timedelta(days=120)).date().isoformat()
STARTS = f"{_DAY}T09:00:00+02:00"
ENDS = f"{_DAY}T17:00:00+02:00"
EARLIER = f"{(timezone.now() + timedelta(days=100)).date().isoformat()}T09:00:00+02:00"


class WriteBase(EventsToolsBase):
    def setUp(self):
        super().setUp()
        self.ws_c = Workspace.objects.create(slug="komunita-c", name="Komunita C")
        WorkspaceMember.objects.create(
            workspace=self.ws_c, user=self.owner, role=WorkspaceMember.ROLE_ADMIN
        )
        WorkspaceMember.objects.create(
            workspace=self.ws_c, user=self.member, role=WorkspaceMember.ROLE_MEMBER
        )

    def write(self, user, tool, args, token=None):
        token = token or self.token_for(user, WRITE)
        response = self.rpc("tools/call", token, {"name": tool, "arguments": args})
        self.assertEqual(response.status_code, 200)
        return response.json()

    # Náhledy v testech standardně schvaluje uživatel na stránce OLAF
    # (testy čekajícího a odmítnutého potvrzení to vypínají).
    auto_approve = True

    def approve(self, user, preview, decision="approve"):
        browser = Client()
        browser.force_login(user)
        path = urlsplit(preview["approval_url"]).path
        return browser.post(path, {"decision": decision})

    def wok(self, user, tool, args, token=None):
        body = self.write(user, tool, args, token)
        self.assertFalse(body["result"]["isError"], body)
        data = body["result"]["structuredContent"]
        self.assert_no_personal_data(data)
        if data.get("status") == "preview" and self.auto_approve:
            self.assertEqual(self.approve(user, data).status_code, 200)
        return data

    def wfail(self, user, tool, args, token=None):
        body = self.write(user, tool, args, token)
        self.assertTrue(body["result"]["isError"], body)
        return body["result"]["content"][0]["text"]

    def confirm(self, user, tool, args, token=None):
        preview = self.wok(user, tool, args, token)
        self.assertEqual(preview["status"], "preview", preview)
        done = self.wok(user, tool, {**args, "confirmation": preview["confirmation"]}, token)
        self.assertEqual(done["status"], "done")
        return preview, done

    def reload(self, event):
        return Event.all_objects.get(pk=event.pk)


class ScopeAndRegistryTests(WriteBase):
    def test_read_token_cannot_write(self):
        body = self.rpc(
            "tools/call", self.token_for(self.owner),
            {"name": "cancel_event", "arguments": {"event_id": self.event.public_id}},
        ).json()
        self.assertEqual(body["error"]["code"], -32602)
        self.assertEqual(self.reload(self.event).status, Event.STATUS_PUBLISHED)

    def test_registry(self):
        writing = {n for n, t in mcp_tools.REGISTRY.items() if t.is_writing}
        self.assertEqual(
            writing,
            {"create_event", "update_event", "add_section", "share_event", "cancel_event",
             "apply_guide_suggestion"},
        )
        for name in writing:
            self.assertEqual(mcp_tools.REGISTRY[name].required_scope, WRITE)
        names = " ".join(mcp_tools.REGISTRY)
        for forbidden in ("delete", "purge", "approve", "reject", "strava", "collaborator"):
            self.assertNotIn(forbidden, names)
        self.assertTrue(mcp_tools.REGISTRY["cancel_event"].destructive)


class CreateEventTests(WriteBase):
    def test_create_in_managed_community_as_draft(self):
        data = self.wok(self.owner, "create_event", {
            "title": "Fiktivní výlet", "starts_at": STARTS, "ends_at": ENDS,
            "timezone": "Europe/Prague", "location": "Fiktivní hora", "description": "Popis",
        } | {"community": "komunita-a"})
        event = Event.objects.get(public_id=data["event"]["id"])
        self.assertEqual((event.workspace, event.status, event.tz), (self.ws, "draft", "Europe/Prague"))
        self.assertEqual(data["event"]["my_roles"], ["organizer"])
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_EVENT_CREATE, target_id=event.pk).exists())
        audit = McpAuditEvent.objects.get(tool="create_event")
        self.assertEqual((audit.kind, audit.outcome), ("tool.write", "ok"))

    def test_create_in_personal_workspace(self):
        data = self.wok(self.member, "create_event", {"title": "Sobota", "starts_at": STARTS, "ends_at": ENDS})
        event = Event.objects.get(public_id=data["event"]["id"])
        self.assertTrue(event.workspace.is_personal)
        self.assertIsNone(data["event"]["community"])
        # Stejný název podruhé = nový koncept s jiným slugem, žádný pád.
        again = self.wok(self.member, "create_event", {"title": "Sobota", "starts_at": STARTS, "ends_at": ENDS})
        self.assertNotEqual(again["event"]["id"], data["event"]["id"])

    def test_create_requires_active_admin(self):
        args = {"title": "X", "starts_at": STARTS, "ends_at": ENDS, "community": "komunita-a"}
        for user in (self.member, self.removed_admin, self.pending_admin, self.outsider,
                     self.participant, self.collaborator):
            self.assertEqual(self.wfail(user, "create_event", args), COMMUNITY_NOT_FOUND, user.email)
        self.assertEqual(
            self.wfail(self.owner, "create_event", {**args, "community": "neexistuje"}),
            COMMUNITY_NOT_FOUND,
        )
        self.assertFalse(Event.objects.filter(title="X").exists())

    def test_create_validation(self):
        base = {"title": "X", "starts_at": STARTS, "ends_at": ENDS}
        self.assertIn("časové pásmo", self.wfail(self.owner, "create_event", {**base, "timezone": "Mars/Base"}))
        self.assertIn("Konec", self.wfail(self.owner, "create_event", {**base, "ends_at": EARLIER}))
        self.assertIn("Neplatný vstup", self.wfail(self.owner, "create_event", {**base, "starts_at": "zitra"}))
        self.assertIn("Neplatný vstup", self.wfail(self.owner, "create_event", {**base, "status": "published"}))


class UpdateEventTests(WriteBase):
    def test_draft_edit_is_immediate(self):
        data = self.wok(self.owner, "update_event", {"event_id": self.draft.public_id, "title": "Nový název"})
        self.assertEqual(data["status"], "done")
        self.assertEqual(self.reload(self.draft).title, "Nový název")

    def test_publish_needs_preview_and_confirmation(self):
        mail.outbox.clear()
        args = {"event_id": self.draft.public_id, "publish": True}
        preview = self.wok(self.owner, "update_event", args)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(self.reload(self.draft).status, Event.STATUS_DRAFT)
        effects = " ".join(preview["preview"]["effects"])
        self.assertIn("zveřejní", effects)
        self.assertIn("upozornění", effects)
        self.assertIn(self.ws.name, effects)
        self.assertEqual(len(mail.outbox), 0)  # náhled nic nerozesílá
        done = self.wok(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]})
        self.assertEqual(done["event"]["status"], "published")
        details = list(
            McpAuditEvent.objects.filter(tool="update_event", kind="tool.write").values_list("detail", flat=True)
        )
        self.assertTrue(McpAuditEvent.objects.filter(kind="confirmation.approved", tool="update_event").exists())
        self.assertEqual(details, ["preview", "confirmed"])

    def test_published_event_and_visibility_need_confirmation(self):
        preview = self.wok(self.collaborator, "update_event", {"event_id": self.event.public_id, "title": "Změna"})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(self.reload(self.event).title, "Akce vylet")
        preview = self.wok(self.owner, "update_event", {"event_id": self.draft.public_id, "visibility": "invite_only"})
        self.assertEqual(preview["status"], "preview")

    def test_confirmation_single_use(self):
        args = {"event_id": self.draft.public_id, "publish": True}
        preview, _done = self.confirm(self.owner, "update_event", args)
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]}),
            "Akce už je zveřejněná.",
        )
        # Opakované použití u operace, jejíž podmínky se nezměnily.
        title_args = {"event_id": self.event.public_id, "title": "Jednou"}
        title_preview, _ = self.confirm(self.owner, "update_event", title_args)
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**title_args, "confirmation": title_preview["confirmation"]}),
            INVALID_MESSAGE,
        )
        token = McpConfirmation.objects.filter(tool="update_event").first()
        self.assertIsNotNone(token.used_at)
        self.assertNotEqual(token.token_hash, preview["confirmation"])  # ukládá se jen hash

    def test_confirmation_bound_to_arguments_user_client_and_tool(self):
        args = {"event_id": self.event.public_id, "title": "Potvrzený název"}
        code = self.wok(self.owner, "update_event", args)["confirmation"]
        tampered = {**args, "title": "Podvržený název", "confirmation": code}
        self.assertEqual(self.wfail(self.owner, "update_event", tampered), INVALID_MESSAGE)
        # Jiný pořadatel téže akce s cizím kódem.
        self.assertEqual(self.wfail(self.admin, "update_event", {**args, "confirmation": code}), INVALID_MESSAGE)
        # Stejný uživatel, ale jiný klient (jiný token = jiná aplikace).
        other_client = self.raw_token(user=self.owner, scope=WRITE)
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**args, "confirmation": code}, token=other_client),
            INVALID_MESSAGE,
        )
        # Jiný nástroj se stejným kódem.
        self.assertEqual(
            self.wfail(self.owner, "cancel_event", {"event_id": self.event.public_id, "confirmation": code}),
            INVALID_MESSAGE,
        )
        self.assertEqual(self.reload(self.event).title, "Akce vylet")
        # Původní kód po neúspěšných pokusech stále funguje (nebyl spotřebován).
        self.wok(self.owner, "update_event", {**args, "confirmation": code})
        self.assertEqual(self.reload(self.event).title, "Potvrzený název")

    def test_confirmation_expires(self):
        args = {"event_id": self.event.public_id, "title": "Pozdě"}
        code = self.wok(self.owner, "update_event", args)["confirmation"]
        McpConfirmation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.wfail(self.owner, "update_event", {**args, "confirmation": code}), INVALID_MESSAGE)
        self.assertEqual(self.reload(self.event).title, "Akce vylet")

    def test_state_change_between_preview_and_confirmation(self):
        args = {"event_id": self.event.public_id, "title": "Po náhledu"}
        code = self.wok(self.owner, "update_event", args)["confirmation"]
        event = self.reload(self.event)
        event.visibility = Event.VISIBILITY_INVITE_ONLY
        event.save()
        self.assertEqual(self.wfail(self.owner, "update_event", {**args, "confirmation": code}), STALE_MESSAGE)
        # Zneplatněný kód už nelze použít ani po návratu stavu.
        self.assertEqual(self.wfail(self.owner, "update_event", {**args, "confirmation": code}), INVALID_MESSAGE)
        self.assertEqual(self.reload(self.event).title, "Akce vylet")
        self.assertTrue(McpAuditEvent.objects.filter(detail="confirmation_stale").exists())

    def test_permission_lost_between_preview_and_confirmation(self):
        args = {"event_id": self.event.public_id, "title": "Bez práva"}
        code = self.wok(self.admin, "update_event", args)["confirmation"]
        WorkspaceMember.objects.filter(workspace=self.ws, user=self.admin).update(
            status=WorkspaceMember.STATUS_REMOVED
        )
        self.assertEqual(self.wfail(self.admin, "update_event", {**args, "confirmation": code}), NOT_FOUND_MESSAGE)
        self.assertEqual(self.reload(self.event).title, "Akce vylet")

    def test_unauthorized_users(self):
        for user in (self.member, self.outsider, self.participant, self.removed_admin,
                     self.pending_admin, self.cancelled_user):
            self.assertEqual(
                self.wfail(user, "update_event", {"event_id": self.event.public_id, "title": "X"}),
                NOT_FOUND_MESSAGE, user.email,
            )
        self.assertEqual(
            self.wfail(self.owner, "update_event", {"event_id": self.foreign.public_id, "title": "X"}),
            NOT_FOUND_MESSAGE,
        )
        self.assertEqual(
            self.wfail(self.owner, "update_event", {"event_id": "neexistuje", "title": "X"}),
            NOT_FOUND_MESSAGE,
        )
        audit = McpAuditEvent.objects.filter(tool="update_event", outcome="denied")
        self.assertEqual(audit.count(), 8)

    def test_closed_and_invalid_requests(self):
        Event.objects.filter(pk=self.event.pk).update(status=Event.STATUS_CANCELLED)
        self.assertIn("Zrušenou", self.wfail(self.owner, "update_event", {"event_id": self.event.public_id, "title": "X"}))
        self.assertIn("alespoň jednu", self.wfail(self.owner, "update_event", {"event_id": self.draft.public_id}))
        self.assertIn("publish", self.wfail(self.owner, "update_event", {"event_id": self.draft.public_id, "publish": False}))
        self.assertIn("Neplatný vstup", self.wfail(self.owner, "update_event", {"event_id": self.draft.public_id, "status": "cancelled"}))
        self.assertIn("Neplatný vstup", self.wfail(
            self.owner, "update_event", {"event_id": self.draft.public_id, "title": "x", "confirmation": "kratky"}
        ))


class AddSectionTests(WriteBase):
    def test_draft_sections_appended(self):
        first = self.wok(self.owner, "add_section", {
            "event_id": self.draft.public_id, "section_type": "prose",
            "content": {"heading": "Program", "body": "Fiktivní text"},
        })
        self.wok(self.owner, "add_section", {
            "event_id": self.draft.public_id, "section_type": "faq",
            "content": {"title": "FAQ", "items": [{"question": "Kdy?", "answer": "Ráno"}]},
        })
        blocks = self.reload(self.draft).blocks
        self.assertEqual([b["type"] for b in blocks], ["prose", "faq"])
        self.assertEqual(blocks[0]["id"], first["section_id"])

    def test_section_validation(self):
        base = {"event_id": self.draft.public_id}
        text = self.wfail(self.owner, "add_section", {**base, "section_type": "prose", "content": {"items": []}})
        self.assertIn("Neplatný vstup", text)
        text = self.wfail(self.owner, "add_section", {**base, "section_type": "prose", "content": {"caption": "x"}})
        self.assertIn("nepatří", text)
        text = self.wfail(self.owner, "add_section", {
            **base, "section_type": "map", "content": {"map_url": "http://fiktivni.example"},
        })
        self.assertIn("Neplatný vstup", text)
        text = self.wfail(self.owner, "add_section", {**base, "section_type": "faq", "content": {"title": "x"}})
        self.assertIn("items", text)  # validace bloků aplikace
        self.assertIn("Neplatný vstup", self.wfail(self.owner, "add_section", {
            **base, "section_type": "organizers", "content": {},
        }))
        self.assertEqual(self.reload(self.draft).blocks, [])

    def test_published_needs_confirmation(self):
        args = {"event_id": self.event.public_id, "section_type": "map",
                "content": {"title": "Trasa", "map_url": "https://mapy.example/fiktivni"}}
        preview = self.wok(self.owner, "add_section", args)
        self.assertEqual(self.reload(self.event).blocks, [])
        self.wok(self.owner, "add_section", {**args, "confirmation": preview["confirmation"]})
        self.assertEqual([b["type"] for b in self.reload(self.event).blocks], ["map"])

    def test_unauthorized(self):
        args = {"event_id": self.draft.public_id, "section_type": "prose", "content": {"body": "x"}}
        for user in (self.member, self.participant, self.outsider, self.removed_admin, self.collaborator):
            self.assertEqual(self.wfail(user, "add_section", args), NOT_FOUND_MESSAGE, user.email)


class ShareEventTests(WriteBase):
    def test_link_only_for_published(self):
        data = self.wok(self.collaborator, "share_event", {"event_id": self.event.public_id})
        self.assertTrue(data["share_link"].endswith(f"/e/{self.event.public_id}"))
        self.assertIn("zveřejněné", self.wfail(self.owner, "share_event", {"event_id": self.draft.public_id}))
        self.assertEqual(
            self.wfail(self.participant, "share_event", {"event_id": self.event.public_id}), NOT_FOUND_MESSAGE
        )

    def test_share_to_managed_community_with_confirmation(self):
        args = {"event_id": self.event.public_id, "communities": ["komunita-c"]}
        preview = self.wok(self.owner, "share_event", args)
        self.assertEqual(preview["preview"]["add_communities"], ["Komunita C"])
        self.assertFalse(self.event.shared_workspaces.exists())
        done = self.wok(self.owner, "share_event", {**args, "confirmation": preview["confirmation"]})
        self.assertEqual(done["shared_communities"], ["Komunita C"])
        self.assertEqual(list(self.event.shared_workspaces.values_list("slug", flat=True)), ["komunita-c"])
        self.assertIn("už je", self.wfail(self.owner, "share_event", args))

    def test_share_targets_checked(self):
        for slugs in (["komunita-b"], ["neexistuje"], ["komunita-a"], ["komunita-c", "komunita-b"]):
            self.assertEqual(
                self.wfail(self.owner, "share_event", {"event_id": self.event.public_id, "communities": slugs}),
                COMMUNITY_NOT_FOUND, slugs,
            )
        WorkspaceMember.objects.filter(workspace=self.ws_c, user=self.owner).update(
            status=WorkspaceMember.STATUS_PENDING
        )
        self.assertEqual(
            self.wfail(self.owner, "share_event", {"event_id": self.event.public_id, "communities": ["komunita-c"]}),
            COMMUNITY_NOT_FOUND,
        )
        self.assertFalse(self.event.shared_workspaces.exists())

    def test_member_sharing_follows_community_policy(self):
        EventCollaboratorFor(self.event, self.member)
        args = {"event_id": self.event.public_id, "communities": ["komunita-c"]}
        self.assertEqual(self.wfail(self.member, "share_event", args), COMMUNITY_NOT_FOUND)
        Workspace.objects.filter(pk=self.ws_c.pk).update(event_sharing_policy=Workspace.EVENT_SHARING_MEMBERS)
        self.confirm(self.member, "share_event", args)
        self.assertTrue(self.event.shared_workspaces.filter(pk=self.ws_c.pk).exists())

    def test_existing_foreign_share_not_dropped(self):
        self.event.shared_workspaces.add(self.other_ws)
        text = self.wfail(self.owner, "share_event", {"event_id": self.event.public_id, "communities": ["komunita-c"]})
        self.assertIn("nespravujete", text)
        self.assertEqual(list(self.event.shared_workspaces.all()), [self.other_ws])


class CancelEventTests(WriteBase):
    def test_cancel_with_confirmation(self):
        mail.outbox.clear()
        args = {"event_id": self.event.public_id, "reason": "Fiktivní špatné počasí"}
        preview = self.wok(self.owner, "cancel_event", args)
        self.assertEqual(preview["preview"]["affected_registrations"], "<5")
        self.assertEqual(self.reload(self.event).status, Event.STATUS_PUBLISHED)
        self.assertEqual(len(mail.outbox), 0)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            done = self.wok(self.owner, "cancel_event", {**args, "confirmation": preview["confirmation"]})
            self.assertEqual(len(mail.outbox), 0)  # e-maily až po uložení zrušení
        self.assertEqual(len(callbacks), 1)
        event = self.reload(self.event)
        self.assertEqual((event.status, event.deleted_at), (Event.STATUS_CANCELLED, None))
        self.assertEqual(done["event"]["status"], "cancelled")
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.ACTION_EVENT_CANCEL, target_id=event.pk).exists())
        self.assertGreaterEqual(len(mail.outbox), 1)  # fiktivní e-maily jen v testovací schránce
        self.assertTrue(all(m.to[0].endswith("@example.invalid") for m in mail.outbox))
        self.assertIn("zrušená", self.wfail(self.owner, "cancel_event", args))
        self.assertEqual(self.wfail(self.owner, "cancel_event", {**args, "confirmation": preview["confirmation"]}),
                         "Akce už je zrušená nebo ukončená.")

    def test_cancel_unauthorized(self):
        for user in (self.participant, self.member, self.outsider, self.removed_admin):
            self.assertEqual(
                self.wfail(user, "cancel_event", {"event_id": self.event.public_id}), NOT_FOUND_MESSAGE
            )
        self.assertEqual(self.reload(self.event).status, Event.STATUS_PUBLISHED)

    def test_registration_change_invalidates_cancel_preview(self):
        args = {"event_id": self.event.public_id}
        code = self.wok(self.owner, "cancel_event", args)["confirmation"]
        newcomer = make_user("novacek@example.invalid")
        RSVP.objects.create(event=self.event, user=newcomer, status=RSVP.STATUS_YES)
        self.assertEqual(self.wfail(self.owner, "cancel_event", {**args, "confirmation": code}), STALE_MESSAGE)
        self.assertEqual(self.reload(self.event).status, Event.STATUS_PUBLISHED)

    def test_event_change_invalidates_cancel_preview(self):
        args = {"event_id": self.event.public_id}
        code = self.wok(self.owner, "cancel_event", args)["confirmation"]
        Event.objects.get(pk=self.event.pk).save()  # jakákoli změna akce (updated_at)
        self.assertEqual(self.wfail(self.owner, "cancel_event", {**args, "confirmation": code}), STALE_MESSAGE)

    def test_repeated_confirmation_executes_once(self):
        args = {"event_id": self.event.public_id}
        code = self.wok(self.owner, "cancel_event", args)["confirmation"]
        self.wok(self.owner, "cancel_event", {**args, "confirmation": code})
        self.assertEqual(
            self.wfail(self.owner, "cancel_event", {**args, "confirmation": code}),
            "Akce už je zrušená nebo ukončená.",
        )
        self.assertEqual(
            AuditLog.objects.filter(action=AuditLog.ACTION_EVENT_CANCEL, target_id=self.event.pk).count(), 1
        )


def EventCollaboratorFor(event, user):
    from events.models import EventCollaborator

    return EventCollaborator.objects.create(event=event, user=user)


class HardeningTests(WriteBase):
    def test_draft_published_concurrently_needs_preview(self):
        """Akce zveřejněná jiným pořadatelem mezi kontrolou a zápisem: bez potvrzení nic."""
        from olaf_mcp import events_write_tools as module

        stale = self.reload(self.draft)
        Event.objects.filter(pk=self.draft.pk).update(status=Event.STATUS_PUBLISHED)
        real = module.managed_event
        calls = []

        def fake(ctx, event_id, *, lock=False):
            calls.append(lock)
            return stale if not lock else real(ctx, event_id, lock=lock)

        with mock.patch.object(module, "managed_event", side_effect=fake):
            text = self.wfail(self.owner, "update_event", {"event_id": self.draft.public_id, "title": "Tichá změna"})
        self.assertIn("přestala být konceptem", text)
        self.assertEqual(self.reload(self.draft).title, "Akce koncept")
        self.assertIn(True, calls)

    def test_share_right_lost_after_confirmation_check(self):
        args = {"event_id": self.event.public_id, "communities": ["komunita-c"]}
        code = self.wok(self.owner, "share_event", args)["confirmation"]
        from olaf_mcp import events_write_tools as module

        real = module.shareable_workspace_ids
        answers = iter([real(self.owner), set()])
        with mock.patch.object(module, "shareable_workspace_ids", side_effect=lambda user: next(answers)):
            text = self.wfail(self.owner, "share_event", {**args, "confirmation": code})
        self.assertEqual(text, COMMUNITY_NOT_FOUND)
        self.assertFalse(self.event.shared_workspaces.exists())

    def test_preview_shows_full_texts(self):
        reason = "Fiktivní důvod " * 30
        preview = self.wok(self.owner, "cancel_event", {"event_id": self.event.public_id, "reason": reason})
        self.assertEqual(preview["preview"]["reason"], reason)

    def test_error_text_hides_contact_data(self):
        from olaf_mcp.events_bridge import ViewResult, error_text

        text = error_text(ViewResult(400, {"title": ["Kontakt fiktivni@example.invalid, +420 123 456 789"]}))
        self.assertNotIn("example.invalid", text)
        self.assertNotIn("456", text)
        self.assertLessEqual(len(error_text(ViewResult(400, {"x": ["a" * 1000]}))), 300)

    def test_confirmations_cleanup(self):
        from olaf_mcp import cleanup

        self.wok(self.owner, "cancel_event", {"event_id": self.event.public_id})
        McpConfirmation.objects.update(expires_at=timezone.now() - timedelta(days=2))
        self.assertEqual(cleanup.run(dry_run=True).confirmations, 1)
        cleanup.run()
        self.assertFalse(McpConfirmation.objects.exists())

    def test_audit_does_not_store_arguments_or_code(self):
        code = self.wok(self.owner, "cancel_event", {"event_id": self.event.public_id, "reason": "Tajný důvod"})["confirmation"]
        for row in McpAuditEvent.objects.values("detail", "tool"):
            self.assertNotIn(code, str(row))
            self.assertNotIn("Tajný", str(row))


class HumanApprovalTests(WriteBase):
    """Změnu musí schválit přihlášený uživatel v OLAF; kód od AI klienta nestačí."""

    auto_approve = False

    def preview(self, user=None, title="Schvalovaná změna"):
        args = {"event_id": self.event.public_id, "title": title}
        return args, self.wok(user or self.owner, "update_event", args)

    def test_code_alone_is_not_enough(self):
        args, preview = self.preview()
        self.assertTrue(preview["approval_url"].startswith(settings.API_PUBLIC_URL.rstrip("/") + "/oauth/confirmations/"))
        self.assertNotIn(preview["confirmation"], preview["approval_url"])
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]}),
            PENDING_MESSAGE,
        )
        self.assertEqual(self.reload(self.event).title, "Akce vylet")
        # Po schválení stejný kód projde (neschválený pokus ho nespotřeboval).
        self.assertEqual(self.approve(self.owner, preview).status_code, 200)
        self.wok(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]})
        self.assertEqual(self.reload(self.event).title, "Schvalovaná změna")

    def test_reject(self):
        args, preview = self.preview()
        response = self.approve(self.owner, preview, decision="reject")
        self.assertContains(response, "odmítnuta")
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]}),
            INVALID_MESSAGE,
        )
        self.assertEqual(self.approve(self.owner, preview).status_code, 404)
        self.assertTrue(McpAuditEvent.objects.filter(kind="confirmation.rejected").exists())

    def test_page_shows_preview_and_get_does_not_approve(self):
        _args, preview = self.preview(title="Nový <b>název</b>")
        browser = Client()
        browser.force_login(self.owner)
        path = urlsplit(preview["approval_url"]).path
        response = browser.get(path)
        self.assertContains(response, "Potvrďte změnu")
        self.assertContains(response, "Nový &lt;b&gt;název&lt;/b&gt;")  # escapováno
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertIsNone(McpConfirmation.objects.get().approved_at)
        self.assertEqual(browser.post(path, {"decision": "neco"}).status_code, 404)
        self.assertIsNone(McpConfirmation.objects.get().approved_at)

    def test_only_owner_session_can_approve(self):
        _args, preview = self.preview()
        path = urlsplit(preview["approval_url"]).path
        # Nepřihlášený (i s tokenem MCP nebo cizím přihlášením) neschválí.
        anonymous = Client()
        response = anonymous.post(
            path, {"decision": "approve"},
            HTTP_AUTHORIZATION=f"Bearer {self.token_for(self.owner, WRITE)}",
        )
        self.assertContains(response, "přihlaste")
        self.assertEqual(self.approve(self.admin, preview).status_code, 404)
        # Ani API token aplikace (Bearer) stránku nepřihlásí.
        from accounts.models import APIToken

        api_token = APIToken.objects.create(user=self.owner, label="fiktivni")
        response = Client().post(path, {"decision": "approve"}, HTTP_AUTHORIZATION=f"Bearer {api_token.key}")
        self.assertContains(response, "přihlaste")
        self.assertIsNone(McpConfirmation.objects.get().approved_at)

    def test_csrf_required(self):
        _args, preview = self.preview()
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        response = browser.post(urlsplit(preview["approval_url"]).path, {"decision": "approve"})
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(McpConfirmation.objects.get().approved_at)

    def test_expired_cannot_be_approved(self):
        _args, preview = self.preview()
        McpConfirmation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.approve(self.owner, preview).status_code, 404)

    def test_page_unavailable_when_mcp_disabled(self):
        _args, preview = self.preview()
        with self.settings(MCP_ENABLED=False):
            self.assertEqual(self.approve(self.owner, preview).status_code, 404)
        self.assertIsNone(McpConfirmation.objects.get().approved_at)

    def test_approved_then_state_changed_is_stale(self):
        args, preview = self.preview()
        self.approve(self.owner, preview)
        Event.objects.get(pk=self.event.pk).save()
        self.assertEqual(
            self.wfail(self.owner, "update_event", {**args, "confirmation": preview["confirmation"]}),
            STALE_MESSAGE,
        )
        self.assertEqual(self.reload(self.event).title, "Akce vylet")
