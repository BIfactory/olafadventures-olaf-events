"""Etapa MCP-E1c: čtecí nástroje OLAF Events (A4).

Testuje hlavně neoprávněný přístup mezi uživateli, komunitami a akcemi,
role, scope a únik osobních údajů. Jen fiktivní uživatelé a data.
"""
from __future__ import annotations

import json
from datetime import timedelta

from django.utils import timezone

from accounts.models import User
from events.models import RSVP, Event, EventCollaborator
from olaf_mcp import tools as mcp_tools
from olaf_mcp.events_tools import NOT_FOUND_MESSAGE
from olaf_mcp.models import McpAuditEvent
from olaf_mcp.tests_mcp_e1a import McpTestBase
from workspaces.models import Workspace, WorkspaceMember

SECRET_MARKERS = (
    "fiktivni.ucastnik",  # e-mail
    "+420 600 000",  # telefon
    "Zdravotni-tajemstvi",  # odpověď v dotazníku
    "Fiktivni-ulice",  # adresa
    "Nouzovy-kontakt",  # nouzový kontakt
    "Ucastnicke-jmeno",  # jméno účastníka
)


def make_user(email, **extra) -> User:
    return User.objects.create_user(
        email=email,
        password="fiktivni-heslo-e1c",
        first_name=extra.pop("first_name", "Fiktivni"),
        last_name=extra.pop("last_name", "Osoba"),
        **extra,
    )


def make_event(workspace, slug, days=10, **extra) -> Event:
    starts = timezone.now() + timedelta(days=days)
    data = {
        "workspace": workspace,
        "slug": slug,
        "title": f"Akce {slug}",
        "starts_at": starts,
        "ends_at": starts + timedelta(hours=4),
        "status": Event.STATUS_PUBLISHED,
        "description": "Fiktivní popis akce.",
        "location_text": "Fiktivní hora",
    }
    data.update(extra)
    return Event.objects.create(**data)


class EventsToolsBase(McpTestBase):
    def setUp(self):
        super().setUp()
        self.owner = make_user("vlastnik@example.invalid")
        self.admin = make_user("spravce@example.invalid")
        self.removed_admin = make_user("odebrany.spravce@example.invalid")
        self.pending_admin = make_user("cekajici.spravce@example.invalid")
        self.member = make_user("clen@example.invalid")
        self.collaborator = make_user("spoluporadatel@example.invalid")
        self.outsider = make_user("cizi@example.invalid")
        self.participant = make_user(
            "fiktivni.ucastnik@example.invalid",
            first_name="Ucastnicke-jmeno",
            phone="+420 600 000 111",
            address="Fiktivni-ulice 1",
            emergency_contact_name="Nouzovy-kontakt",
        )
        self.ws = Workspace.objects.create(slug="komunita-a", name="Komunita A")
        self.other_ws = Workspace.objects.create(slug="komunita-b", name="Komunita B")
        add = WorkspaceMember.objects.create
        add(workspace=self.ws, user=self.owner, role=WorkspaceMember.ROLE_OWNER)
        add(workspace=self.ws, user=self.admin, role=WorkspaceMember.ROLE_ADMIN)
        add(
            workspace=self.ws,
            user=self.removed_admin,
            role=WorkspaceMember.ROLE_ADMIN,
            status=WorkspaceMember.STATUS_REMOVED,
        )
        add(
            workspace=self.ws,
            user=self.pending_admin,
            role=WorkspaceMember.ROLE_ADMIN,
            status=WorkspaceMember.STATUS_PENDING,
        )
        add(workspace=self.ws, user=self.member, role=WorkspaceMember.ROLE_MEMBER)
        add(workspace=self.other_ws, user=self.outsider, role=WorkspaceMember.ROLE_OWNER)

        self.event = make_event(self.ws, "vylet")
        self.draft = make_event(self.ws, "koncept", status=Event.STATUS_DRAFT)
        self.past = make_event(self.ws, "minula", days=-30)
        self.foreign = make_event(self.other_ws, "cizi-akce")
        EventCollaborator.objects.create(event=self.event, user=self.collaborator)
        self.rsvp = RSVP.objects.create(
            event=self.event,
            user=self.participant,
            status=RSVP.STATUS_YES,
            questionnaire_answers={"zdravi": "Zdravotni-tajemstvi"},
        )
        self.cancelled_user = make_user("zruseny@example.invalid")
        RSVP.objects.create(
            event=self.event, user=self.cancelled_user, status=RSVP.STATUS_CANCELLED
        )
        self.waiting_user = make_user("ceka@example.invalid")
        RSVP.objects.create(
            event=self.event,
            user=self.waiting_user,
            status=RSVP.STATUS_WAITLIST,
            waitlist_position=1,
        )
        self.tokens = {}

    def token_for(self, user, scope="events:read"):
        key = (user.pk, scope)
        if key not in self.tokens:
            self.tokens[key] = self.raw_token(user=user, scope=scope)
        return self.tokens[key]

    def call(self, user, tool, arguments=None, scope="events:read"):
        params = {"name": tool, "arguments": arguments or {}}
        response = self.rpc("tools/call", self.token_for(user, scope), params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def ok(self, user, tool, arguments=None):
        body = self.call(user, tool, arguments)
        self.assertFalse(body["result"]["isError"], body)
        return body["result"]["structuredContent"]

    def denied(self, user, tool, arguments=None):
        body = self.call(user, tool, arguments)
        self.assertTrue(body["result"]["isError"], body)
        self.assertEqual(body["result"]["content"][0]["text"], NOT_FOUND_MESSAGE)
        return body

    def event_ids(self, user, **args):
        return {e["id"] for e in self.ok(user, "list_events", args)["events"]}

    def assert_no_personal_data(self, payload):
        text = json.dumps(payload, ensure_ascii=False)
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, text)
        for key in ("email", "phone", "questionnaire", "cancel_token", "document", "user_id"):
            self.assertNotIn(f'"{key}', text)


class ListEventsTests(EventsToolsBase):
    def test_roles_see_only_their_events(self):
        self.assertEqual(
            self.event_ids(self.owner),
            {self.event.public_id, self.draft.public_id, self.past.public_id},
        )
        self.assertEqual(self.event_ids(self.admin), self.event_ids(self.owner))
        self.assertEqual(self.event_ids(self.participant), {self.event.public_id})
        self.assertEqual(self.event_ids(self.collaborator), {self.event.public_id})
        self.assertEqual(self.event_ids(self.outsider), {self.foreign.public_id})
        # Běžný člen akce komunity nepořádá a není na nich přihlášený.
        self.assertEqual(self.event_ids(self.member), set())
        self.assertEqual(self.event_ids(self.cancelled_user), set())

    def test_inactive_admin_gets_no_organizer_access(self):
        for user in (self.removed_admin, self.pending_admin):
            self.assertEqual(self.event_ids(user), set(), user.email)

    def test_roles_and_filters(self):
        RSVP.objects.create(event=self.event, user=self.owner, status=RSVP.STATUS_YES)
        events = {e["id"]: e for e in self.ok(self.owner, "list_events")["events"]}
        self.assertEqual(events[self.event.public_id]["my_roles"], ["organizer", "participant"])
        self.assertEqual(self.event_ids(self.owner, role="participant"), {self.event.public_id})
        self.assertNotIn(self.past.public_id, self.event_ids(self.owner, period="upcoming"))
        self.assertEqual(self.event_ids(self.owner, period="past"), {self.past.public_id})
        body = self.call(self.owner, "list_events", {"role": "admin"})
        self.assertTrue(body["result"]["isError"])

    def test_soft_deleted_events_hidden(self):
        Event.objects.filter(pk=self.event.pk).update(deleted_at=timezone.now())
        self.assertNotIn(self.event.public_id, self.event_ids(self.owner))
        self.assertEqual(self.event_ids(self.participant), set())

    def test_pagination(self):
        for index in range(25):
            make_event(self.ws, f"hromadna-{index:02d}", days=index + 40)
        first = self.ok(self.owner, "list_events", {"limit": 10})
        self.assertEqual(len(first["events"]), 10)
        seen = {e["id"] for e in first["events"]}
        cursor = first["nextCursor"]
        while cursor:
            page = self.ok(self.owner, "list_events", {"limit": 10, "cursor": cursor})
            seen |= {e["id"] for e in page["events"]}
            cursor = page["nextCursor"]
        self.assertEqual(len(seen), 28)
        # Kurzor je vázaný na filtr: s jiným filtrem neplatí.
        moved = self.call(self.owner, "list_events", {"cursor": first["nextCursor"], "period": "past"})
        self.assertTrue(moved["result"]["isError"])
        stolen = self.call(self.participant, "list_events", {"cursor": first["nextCursor"]})
        self.assertTrue(stolen["result"]["isError"])

    def test_no_personal_data(self):
        self.assert_no_personal_data(self.ok(self.owner, "list_events"))
        for item in self.ok(self.participant, "list_events")["events"]:
            self.assertEqual(
                set(item),
                {"id", "title", "starts_at", "ends_at", "timezone", "status",
                 "visibility", "location", "community", "my_roles"},
            )

    def test_shared_workspace_admin_gets_no_access(self):
        self.event.shared_workspaces.add(self.other_ws)
        self.assertNotIn(self.event.public_id, self.event_ids(self.outsider))
        self.denied(self.outsider, "get_event", {"event_id": self.event.public_id})
        self.denied(self.outsider, "list_registrations", {"event_id": self.event.public_id})

    def test_collaborator_who_is_also_participant(self):
        RSVP.objects.create(event=self.event, user=self.collaborator, status=RSVP.STATUS_YES)
        events = self.ok(self.collaborator, "list_events")["events"]
        self.assertEqual(events[0]["my_roles"], ["organizer", "participant"])


class GetEventTests(EventsToolsBase):
    def test_organizer_view_has_counts(self):
        data = self.ok(self.admin, "get_event", {"event_id": self.event.public_id})
        self.assertEqual(data["my_roles"], ["organizer"])
        summary = data["registration_summary"]
        self.assertEqual(summary["total"], "<5")
        self.assertEqual(summary["by_status"]["waitlist"], "<5")
        self.assertEqual(summary["organizers"], 0)
        self.assertIsNone(data["my_registration"])
        self.assert_no_personal_data(data)

    def test_participant_view_has_only_own_status(self):
        data = self.ok(self.participant, "get_event", {"event_id": self.event.public_id})
        self.assertEqual(data["my_roles"], ["participant"])
        self.assertEqual(data["my_registration"], {"status": "yes", "waitlist_position": None})
        self.assertIsNone(data["registration_summary"])

    def test_unrelated_users_cannot_read(self):
        for user in (self.outsider, self.member, self.removed_admin, self.pending_admin,
                     self.cancelled_user):
            self.denied(user, "get_event", {"event_id": self.event.public_id})
        # Ani pořadatel komunity A nečte akci komunity B.
        self.denied(self.owner, "get_event", {"event_id": self.foreign.public_id})
        # Koncept vidí jen pořadatel, i když má účastník přihlášku.
        self.denied(self.participant, "get_event", {"event_id": self.draft.public_id})
        RSVP.objects.create(event=self.draft, user=self.participant, status=RSVP.STATUS_YES)
        self.denied(self.participant, "get_event", {"event_id": self.draft.public_id})
        self.ok(self.owner, "get_event", {"event_id": self.draft.public_id})

    def test_unknown_and_deleted_look_the_same(self):
        self.denied(self.owner, "get_event", {"event_id": "neexistuje"})
        Event.objects.filter(pk=self.event.pk).update(deleted_at=timezone.now())
        self.denied(self.owner, "get_event", {"event_id": self.event.public_id})

    def test_invalid_input(self):
        for args in ({}, {"event_id": "A" * 40}, {"event_id": "ab'; drop"}):
            body = self.call(self.owner, "get_event", args)
            self.assertTrue(body["result"]["isError"])
            self.assertIn("Neplatný vstup", body["result"]["content"][0]["text"])


class ListRegistrationsTests(EventsToolsBase):
    def add_rsvps(self, count, event=None, **fields):
        event = event or self.event
        start = RSVP.objects.count()
        for index in range(count):
            RSVP.objects.create(
                event=event,
                user=make_user(f"hromadny{start + index}@example.invalid"),
                **{"status": RSVP.STATUS_YES, **fields},
            )

    def test_only_aggregates_no_individual_records(self):
        data = self.ok(self.owner, "list_registrations", {"event_id": self.event.public_id})
        self.assertEqual(
            set(data) - {"nextCursor"},
            {"event_id", "detail_available", "small_group_threshold", "total",
             "organizers", "by_status", "by_payment", "attendance"},
        )
        self.assertFalse(data["detail_available"])
        self.assertNotIn("registrations", data)
        self.assert_no_personal_data(data)
        text = json.dumps(data)
        self.assertNotIn(str(self.rsvp.pk), text.replace(self.event.public_id, ""))

    def test_small_groups_suppressed(self):
        # 1 potvrzený + 1 čekatel: vše malé skupiny.
        data = self.ok(self.owner, "list_registrations", {"event_id": self.event.public_id})
        self.assertEqual(data["total"], "<5")
        self.assertEqual(data["by_status"]["yes"], "<5")
        self.assertEqual(data["by_status"]["waitlist"], "<5")
        self.assertEqual(data["by_status"]["no"], 0)
        self.assertEqual(data["organizers"], 0)

    def test_large_groups_exact_and_no_derivation(self):
        self.add_rsvps(9)  # yes: 10 celkem
        self.add_rsvps(6, status=RSVP.STATUS_MAYBE)
        data = self.ok(self.owner, "list_registrations", {"event_id": self.event.public_id})
        self.assertEqual(data["total"], 17)
        statuses = data["by_status"]
        self.assertEqual(statuses["yes"], 10)
        self.assertEqual(statuses["waitlist"], "<5")
        # Jediná malá buňka by šla dopočítat z celku -> skryje se i nejmenší další.
        self.assertEqual(statuses["maybe"], "<5")
        known = sum(v for v in statuses.values() if isinstance(v, int))
        self.assertLess(known, data["total"] - 1)

    def test_collaborator_and_admin_allowed(self):
        for user in (self.admin, self.collaborator):
            self.ok(user, "list_registrations", {"event_id": self.event.public_id})

    def test_others_denied(self):
        for user in (self.participant, self.member, self.outsider, self.removed_admin,
                     self.pending_admin, self.cancelled_user):
            self.denied(user, "list_registrations", {"event_id": self.event.public_id})
        self.denied(self.owner, "list_registrations", {"event_id": self.foreign.public_id})
        self.denied(self.collaborator, "list_registrations", {"event_id": self.draft.public_id})

    def test_old_detail_arguments_rejected(self):
        for args in ({"event_id": self.event.public_id, "status": ["yes"]},
                     {"event_id": self.event.public_id, "cursor": "x"}):
            body = self.call(self.owner, "list_registrations", args)
            self.assertTrue(body["result"]["isError"])

    def test_participant_detail_has_no_personal_data(self):
        self.assert_no_personal_data(
            self.ok(self.participant, "get_event", {"event_id": self.event.public_id})
        )


class SafeTextTests(EventsToolsBase):
    def test_contacts_hidden_in_short_texts(self):
        Event.objects.filter(pk=self.event.pk).update(
            title="Výlet, info na fiktivni.ucastnik@example.invalid",
            location_text="Sraz u chaty, volejte +420 600 000 222",
        )
        for data in (
            self.ok(self.owner, "get_event", {"event_id": self.event.public_id}),
            self.ok(self.owner, "list_events"),
        ):
            self.assert_no_personal_data(data)
            self.assertIn("[skryto]", json.dumps(data, ensure_ascii=False))

    def test_long_free_texts_not_exposed(self):
        Event.objects.filter(pk=self.event.pk).update(
            description="Zdravotni-tajemstvi a Ucastnicke-jmeno",
            meeting_point_text="Fiktivni-ulice 1",
        )
        data = self.ok(self.owner, "get_event", {"event_id": self.event.public_id})
        self.assertNotIn("description", data)
        self.assertNotIn("meeting_point", data)
        self.assert_no_personal_data(data)

    def test_ordinary_text_unchanged(self):
        from olaf_mcp.events_tools import safe_text

        self.assertEqual(safe_text("Sněžka 1603 m, start 8:30"), "Sněžka 1603 m, start 8:30")
        self.assertEqual(safe_text("Volat 604 123 456"), "Volat [skryto]")


class ListCommunitiesTests(EventsToolsBase):
    def test_only_active_memberships(self):
        def slugs(user):
            return {c["slug"] for c in self.ok(user, "list_communities")["communities"]}

        self.assertEqual(slugs(self.owner), {"komunita-a"})
        self.assertEqual(slugs(self.member), {"komunita-a"})
        self.assertEqual(slugs(self.outsider), {"komunita-b"})
        self.assertEqual(slugs(self.removed_admin), set())
        self.assertEqual(slugs(self.pending_admin), set())
        self.assertEqual(slugs(self.participant), set())
        data = self.ok(self.admin, "list_communities")
        self.assertEqual(data["communities"][0]["my_role"], "admin")
        self.assertEqual(set(data["communities"][0]), {"slug", "name", "my_role", "visibility"})

    def test_personal_workspace_excluded(self):
        personal = Workspace.objects.create(slug="osobni-x", name="Osobní", is_personal=True)
        WorkspaceMember.objects.create(workspace=personal, user=self.member, role="owner")
        slugs = {c["slug"] for c in self.ok(self.member, "list_communities")["communities"]}
        self.assertNotIn("osobni-x", slugs)


class ScopeAndAuditTests(EventsToolsBase):
    def test_write_only_token_cannot_read(self):
        token = self.token_for(self.owner, scope="events:write")
        listed = self.rpc("tools/list", token).json()["result"]["tools"]
        self.assertTrue(all(not t["annotations"]["readOnlyHint"] for t in listed))
        body = self.rpc("tools/call", token, {"name": "list_events"}).json()
        self.assertEqual(body["error"]["code"], -32602)

    def test_tools_are_read_only_and_members_deferred(self):
        tools = self.rpc("tools/list", self.token_for(self.owner)).json()["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertTrue({"list_events", "get_event", "list_registrations", "list_communities"} <= names)
        self.assertNotIn("list_members", names)
        self.assertFalse(any("strava" in name for name in mcp_tools.REGISTRY))
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(mcp_tools.REGISTRY[tool["name"]].is_writing)

    def test_reads_and_denials_are_audited(self):
        self.ok(self.owner, "get_event", {"event_id": self.event.public_id})
        self.denied(self.outsider, "list_registrations", {"event_id": self.event.public_id})
        ok = McpAuditEvent.objects.get(tool="get_event")
        self.assertEqual((ok.kind, ok.outcome, ok.user_id), ("tool.read", "ok", self.owner.pk))
        denied = McpAuditEvent.objects.get(tool="list_registrations")
        self.assertEqual((denied.outcome, denied.detail), ("denied", "permission_denied"))
        stored = json.dumps(list(McpAuditEvent.objects.values()), default=str)
        self.assertNotIn(self.event.public_id, stored)
