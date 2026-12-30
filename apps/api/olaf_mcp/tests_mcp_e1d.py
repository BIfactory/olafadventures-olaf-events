"""Etapa MCP-E1d: správa a distribuce skillů (A7, A8, T7, T8).

Jen fiktivní uživatelé a fiktivní obsah skillů.
"""
from __future__ import annotations

from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import Client, override_settings
from django.utils import timezone

from events.models import RSVP, Event
from olaf_mcp import skills
from olaf_mcp.models import McpAuditEvent, Skill, SkillChange, SkillVersion
from olaf_mcp.roles import user_roles
from olaf_mcp.tests_mcp_e1c import EventsToolsBase, make_user

FAKE = "Fiktivní testovací obsah skillu"


def make_skill(code, *, roles=(), for_all=False, publish=True, actor=None, content=None):
    skill = Skill.objects.create(code=code)
    version = skills.create_draft(
        skill, actor, title=f"Skill {code}", description=f"Popis {code}",
        content=content or f"{FAKE} {code} v1", roles=list(roles), for_all_users=for_all,
    )
    if publish:
        skills.publish(version, actor)
    skill.refresh_from_db()
    return skill, version


class SkillsBase(EventsToolsBase):
    def prompts(self, user, scope="events:read"):
        body = self.rpc("prompts/list", self.token_for(user, scope), {}).json()
        return {p["name"] for p in body["result"]["prompts"]}

    def get_prompt(self, user, name, scope="events:read", **extra):
        return self.rpc(
            "prompts/get", self.token_for(user, scope), {"name": name, **extra}
        ).json()

    def prompt_text(self, user, name):
        body = self.get_prompt(user, name)
        self.assertIn("result", body, body)
        return body["result"]["messages"][0]["content"]["text"]

    def assert_prompt_hidden(self, user, name, scope="events:read"):
        body = self.get_prompt(user, name, scope)
        self.assertEqual(body["error"], {"code": -32602, "message": "Unknown prompt"})
        tool = self.call(user, "get_skill", {"code": name}, scope=scope) if scope == "events:read" else None
        if tool is not None:
            self.assertTrue(tool["result"]["isError"])
            self.assertEqual(
                tool["result"]["content"][0]["text"], skills.NOT_FOUND_MESSAGE
            )
            listed = self.ok(user, "list_skills")["skills"]
            self.assertNotIn(name, {s["code"] for s in listed})


class RolesTests(SkillsBase):
    def test_roles_derived_from_existing_data(self):
        self.assertEqual(user_roles(self.owner), {"organizer", "community_admin"})
        self.assertEqual(user_roles(self.admin), {"organizer", "community_admin"})
        self.assertEqual(user_roles(self.collaborator), {"organizer"})
        self.assertEqual(user_roles(self.participant), {"participant"})
        for user in (self.member, self.removed_admin, self.pending_admin, self.cancelled_user):
            self.assertEqual(user_roles(user), set(), user.email)

    def test_staff_flag_gives_no_role(self):
        staff = make_user("tvurce@example.invalid", is_staff=True, is_superuser=True)
        self.assertEqual(user_roles(staff), set())


class DistributionTests(SkillsBase):
    def test_role_based_availability(self):
        make_skill("pro-vsechny", for_all=True)
        make_skill("pro-organizatory", roles=["organizer"])
        make_skill("pro-ucastniky", roles=["participant"])
        make_skill("pro-spravce", roles=["community_admin"])
        self.assertEqual(
            self.prompts(self.owner), {"pro-vsechny", "pro-organizatory", "pro-spravce"}
        )
        self.assertEqual(self.prompts(self.collaborator), {"pro-vsechny", "pro-organizatory"})
        self.assertEqual(self.prompts(self.participant), {"pro-vsechny", "pro-ucastniky"})
        self.assertEqual(self.prompts(self.member), {"pro-vsechny"})
        self.assertEqual(self.prompts(self.removed_admin), {"pro-vsechny"})
        self.assert_prompt_hidden(self.participant, "pro-organizatory")
        self.assert_prompt_hidden(self.member, "pro-spravce")
        self.assertIn("pro-organizatory v1", self.prompt_text(self.collaborator, "pro-organizatory"))

    def test_prompt_format(self):
        make_skill("format", for_all=True)
        body = self.rpc("prompts/list", self.token_for(self.member), {}).json()
        self.assertEqual(
            body["result"]["prompts"],
            [{"name": "format", "title": "Skill format", "description": "Popis format",
              "arguments": []}],
        )
        result = self.get_prompt(self.member, "format")["result"]
        self.assertEqual(result["description"], "Popis format")
        self.assertEqual(
            result["messages"],
            [{"role": "user", "content": {"type": "text", "text": f"{FAKE} format v1"}}],
        )

    def test_tools_match_prompts(self):
        _skill, version = make_skill("nastroje", for_all=True)
        listed = self.ok(self.member, "list_skills")["skills"]
        self.assertEqual([s["code"] for s in listed], ["nastroje"])
        self.assertEqual(listed[0]["version"], 1)
        data = self.ok(self.member, "get_skill", {"code": "nastroje"})
        self.assertEqual(data["content"], version.content)
        self.assertEqual(data["version"], 1)

    def test_draft_never_distributed(self):
        _skill, _draft = make_skill("jen-koncept", for_all=True, publish=False)
        superuser = make_user("koncept.tvurce@example.invalid", is_staff=True, is_superuser=True)
        for user in (self.member, self.owner, superuser):
            self.assertNotIn("jen-koncept", self.prompts(user))
            self.assert_prompt_hidden(user, "jen-koncept")

    def test_only_current_published_version_served(self):
        skill, v1 = make_skill("verze", for_all=True)
        v2 = skills.create_draft(skill, None, source=v1, content=f"{FAKE} verze v2 koncept")
        self.assertIn("verze v1", self.prompt_text(self.member, "verze"))
        skills.publish(v2, None)
        # Bez nasazení: další požadavek vrací novou verzi.
        self.assertIn("verze v2", self.prompt_text(self.member, "verze"))
        v3 = skills.create_draft(skill, None, source=v2, content=f"{FAKE} verze v3 koncept")
        self.assertIn("verze v2", self.prompt_text(self.member, "verze"))
        self.assertEqual(self.ok(self.member, "get_skill", {"code": "verze"})["version"], 2)
        # Neexistuje způsob, jak si vyžádat konkrétní (starší nebo rozpracovanou) verzi.
        for args in ({"code": "verze", "version": 1}, {"code": "verze", "version": v3.number}):
            self.assertTrue(self.call(self.member, "get_skill", args)["result"]["isError"])
        body = self.get_prompt(self.member, "verze", arguments={"version": "1"})
        self.assertEqual(body["error"]["code"], -32602)

    def test_rollback_restores_previous_version(self):
        skill, v1 = make_skill("navrat", for_all=True)
        v2 = skills.create_draft(skill, None, source=v1, content=f"{FAKE} navrat v2")
        skills.publish(v2, None)
        skills.rollback(v1, None)
        self.assertIn("navrat v1", self.prompt_text(self.member, "navrat"))
        with self.assertRaises(skills.SkillError):
            skills.rollback(v1, None)
        v3 = skills.create_draft(skill, None, source=v2)
        with self.assertRaises(skills.SkillError):
            skills.rollback(v3, None)  # na koncept vrátit nelze

    def test_rollback_also_restores_roles(self):
        skill, v1 = make_skill("role-navrat", roles=["organizer"])
        v2 = skills.create_draft(skill, None, source=v1, roles=[], for_all_users=True)
        skills.publish(v2, None)
        self.assertIn("role-navrat", self.prompts(self.member))
        skills.rollback(v1, None)
        self.assertNotIn("role-navrat", self.prompts(self.member))

    def test_inactive_skill_hidden(self):
        skill, _v = make_skill("vypnuty", for_all=True)
        Skill.objects.filter(pk=skill.pk).update(is_active=False)
        self.assertNotIn("vypnuty", self.prompts(self.member))
        self.assert_prompt_hidden(self.member, "vypnuty")

    def test_scope_required(self):
        make_skill("scope", for_all=True)
        self.assertEqual(self.prompts(self.member, scope="events:write"), set())
        self.assert_prompt_hidden(self.member, "scope", scope="events:write")
        body = self.rpc(
            "tools/call", self.token_for(self.member, "events:write"),
            {"name": "get_skill", "arguments": {"code": "scope"}},
        ).json()
        self.assertEqual(body["error"]["code"], -32602)

    def test_unknown_and_forbidden_identical(self):
        make_skill("tajny", roles=["organizer"])
        hidden = self.get_prompt(self.member, "tajny")
        unknown = self.get_prompt(self.member, "neexistuje")
        self.assertEqual(hidden["error"], unknown["error"])
        for name in (None, 5, "x" * 500, ["tajny"]):
            body = self.rpc("prompts/get", self.token_for(self.member), {"name": name}).json()
            self.assertEqual(body["error"]["code"], -32602)
        bad = self.call(self.member, "get_skill", {"code": "TAJNY"})
        self.assertIn("Neplatný vstup", bad["result"]["content"][0]["text"])

    def test_prompt_arguments_rejected(self):
        make_skill("bez-argumentu", for_all=True)
        body = self.get_prompt(self.member, "bez-argumentu", arguments={"x": "y"})
        self.assertEqual(body["error"]["code"], -32602)
        self.assertIn("result", self.get_prompt(self.member, "bez-argumentu", arguments={}))

    def test_list_skills_cursor_bound_to_user(self):
        for index in range(3):
            make_skill(f"kurzor-{index}", for_all=True)
        first = self.ok(self.member, "list_skills", {"limit": 2})
        self.assertEqual(len(first["skills"]), 2)
        stolen = self.call(self.owner, "list_skills", {"cursor": first["nextCursor"]})
        self.assertTrue(stolen["result"]["isError"])
        prompts_cursor = self.rpc("prompts/list", self.token_for(self.member), {}).json()
        self.assertNotIn("nextCursor", prompts_cursor["result"])
        rest = self.ok(self.member, "list_skills", {"limit": 2, "cursor": first["nextCursor"]})
        self.assertEqual([s["code"] for s in rest["skills"]], ["kurzor-2"])

    def test_get_skill_denial_identical_and_audited(self):
        make_skill("tajny-nastroj", roles=["organizer"])
        hidden = self.call(self.member, "get_skill", {"code": "tajny-nastroj"})
        unknown = self.call(self.member, "get_skill", {"code": "neexistuje"})
        self.assertEqual(hidden["result"], unknown["result"])
        events = McpAuditEvent.objects.filter(tool="get_skill").values_list("outcome", "detail")
        self.assertEqual(set(events), {("denied", "permission_denied")})
        self.assertFalse(McpAuditEvent.objects.filter(detail__contains="tajny").exists())

    @override_settings(MCP_ENABLED=False)
    def test_prompts_unreachable_when_disabled(self):
        make_skill("vypnuto", for_all=True)
        response = self.rpc("prompts/list", self.token_for(self.member), {})
        self.assertEqual(response.status_code, 404)

    def test_prompts_pagination(self):
        for index in range(55):
            make_skill(f"hromadny-{index:02d}", for_all=True)
        token = self.token_for(self.member)
        first = self.rpc("prompts/list", token, {}).json()["result"]
        self.assertEqual(len(first["prompts"]), 50)
        second = self.rpc("prompts/list", token, {"cursor": first["nextCursor"]}).json()["result"]
        self.assertEqual(len(second["prompts"]), 5)
        self.assertNotIn("nextCursor", second)
        stolen = self.rpc(
            "prompts/list", self.token_for(self.owner), {"cursor": first["nextCursor"]}
        ).json()
        self.assertEqual(stolen["error"]["code"], -32602)

    def test_prompt_reads_audited(self):
        make_skill("audit", for_all=True)
        make_skill("audit-tajny", roles=["organizer"])
        self.prompt_text(self.member, "audit")
        self.get_prompt(self.member, "audit-tajny")
        events = McpAuditEvent.objects.filter(kind="prompt.read").order_by("id")
        self.assertEqual(
            [(e.tool, e.outcome, e.detail) for e in events],
            [("audit", "ok", ""), ("", "denied", "unknown_prompt")],
        )
        self.assertTrue(all(e.user_id == self.member.pk for e in events))


class RoleEdgeTests(SkillsBase):
    def test_participant_needs_valid_registration(self):
        for status, expected in (
            (RSVP.STATUS_NO, set()), (RSVP.STATUS_MAYBE, set()),
            (RSVP.STATUS_WAITLIST, {"participant"}), (RSVP.STATUS_PENDING_APPROVAL, {"participant"}),
        ):
            RSVP.objects.filter(pk=self.rsvp.pk).update(status=status)
            self.assertEqual(user_roles(self.participant), expected, status)

    def test_roles_follow_current_data(self):
        make_skill("dynamicke", roles=["organizer"])
        self.assertIn("dynamicke", self.prompts(self.collaborator))
        Event.objects.filter(pk=self.event.pk).update(deleted_at=timezone.now())
        self.assertNotIn("dynamicke", self.prompts(self.collaborator))
        self.assertEqual(user_roles(self.participant), set())

    def test_superuser_gets_no_role_restricted_skill(self):
        make_skill("jen-organizator", roles=["organizer"])
        superuser = make_user("su.mcp@example.invalid", is_staff=True, is_superuser=True)
        self.assertEqual(self.prompts(superuser), set())
        self.assert_prompt_hidden(superuser, "jen-organizator")

    def test_inactive_user_rejected(self):
        make_skill("neaktivni", for_all=True)
        token = self.token_for(self.member)
        type(self.member).objects.filter(pk=self.member.pk).update(is_active=False)
        response = self.rpc("prompts/list", token, {})
        self.assertEqual(response.status_code, 401)

    def test_role_registry_fail_closed(self):
        from olaf_mcp import roles

        with mock.patch.object(roles, "_sealed", False), self.assertRaises(ValueError):
            roles.register_role(roles.Role("organizer", "Duplicitní", lambda u: True, domain="events"))

        def broken(user):
            raise RuntimeError("fiktivní chyba")

        extra = {"rozbita": roles.Role("rozbita", "R", broken, domain="events")}
        with mock.patch.dict(roles.ROLES, extra), self.assertLogs("olaf_mcp", level="ERROR"):
            self.assertNotIn("rozbita", user_roles(self.owner))


class ModelRulesTests(SkillsBase):
    def test_published_version_immutable(self):
        _skill, version = make_skill("nemenny", for_all=True)
        version.content = "Změněný obsah"
        with self.assertRaises(ValidationError):
            version.save()
        version.refresh_from_db()
        version.roles = ["organizer"]
        with self.assertRaises(ValidationError):
            version.save()
        with self.assertRaises(ValidationError):
            version.delete()

    def test_bulk_operations_and_code_guarded(self):
        skill, _v1 = make_skill("hromadne", for_all=True)
        with self.assertRaises(ValidationError):
            SkillVersion.objects.filter(skill=skill).update(content="X")
        with self.assertRaises(ValidationError):
            SkillVersion.objects.filter(skill=skill).delete()
        published = SkillVersion.objects.get(skill=skill)
        published.content = "X"
        with self.assertRaises(ValidationError), transaction.atomic():
            SkillVersion.objects.bulk_update([published], ["content"])
        with self.assertRaises(ValidationError):
            skill.delete()
        with self.assertRaises(ValidationError):
            Skill.objects.filter(pk=skill.pk).delete()
        published.refresh_from_db()
        self.assertEqual(published.content, f"{FAKE} hromadne v1")
        skill.code = "jiny-kod"
        with self.assertRaises(ValidationError):
            skill.save()
        # Skill jen s konceptem smazat lze.
        draft_only = Skill.objects.create(code="jen-koncept-smazat")
        skills.create_draft(draft_only, None, title="T", content=FAKE, for_all_users=True)
        Skill.objects.filter(pk=draft_only.pk).delete()
        self.assertFalse(Skill.objects.filter(code="jen-koncept-smazat").exists())

    def test_large_content_served(self):
        content = "Žluťoučký kůň " * 4000  # ~ 60 kB v UTF-8
        content = content.encode("utf-8")[:60000].decode("utf-8", "ignore")
        make_skill("velky", for_all=True, content=content)
        self.assertEqual(self.ok(self.member, "get_skill", {"code": "velky"})["content"], content)
        self.assertEqual(self.prompt_text(self.member, "velky"), content)

    def test_publish_requires_audience(self):
        skill = Skill.objects.create(code="bez-publika")
        draft = skills.create_draft(skill, None, title="T", content=FAKE)
        with self.assertRaises(skills.SkillError):
            skills.publish(draft, None)
        skills.publish(skills.create_draft(skill, None, source=draft, for_all_users=True), None)
        with self.assertRaises(skills.SkillError):
            skills.publish(SkillVersion.objects.get(skill=skill, number=2), None)

    def test_validation(self):
        skill = Skill.objects.create(code="validace")
        for fields in (
            {"content": "x" * 60001},
            {"content": "   "},
            {"content": "ok\x00"},
            {"content": "skryto\u202e"},
            {"description": "neviditelne\u200b"},
            {"title": "T\x7f"},
            {"roles": ["guide"]},
            {"roles": ["organizer", "organizer"]},
        ):
            with self.assertRaises(ValidationError, msg=str(fields)[:40]):
                skills.create_draft(skill, None, **{"title": "T", "content": FAKE, **fields})
        with self.assertRaises(ValidationError):
            Skill(code="Neplatny Kod").full_clean()

    def test_changes_audited(self):
        curator = make_user("kurator@example.invalid", is_staff=True)
        skill, v1 = make_skill("audit-zmen", for_all=True, actor=curator)
        v2 = skills.create_draft(skill, curator, source=v1)
        skills.publish(v2, curator)
        skills.rollback(v1, curator)
        log = list(
            SkillChange.objects.filter(skill_code="audit-zmen")
            .order_by("id")
            .values_list("action", "version_number", "previous_version_number", "actor_id")
        )
        self.assertEqual(
            log,
            [
                ("version.created", 1, None, curator.pk),
                ("version.published", 1, None, curator.pk),
                ("version.created", 2, None, curator.pk),
                ("version.published", 2, 1, curator.pk),
                ("version.rolled_back", 1, 2, curator.pk),
            ],
        )


# Admin v testech bez manifestu statických souborů (bez collectstatic).
TEST_STORAGES = {
    **settings.STORAGES,
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=TEST_STORAGES)
class AdminTests(SkillsBase):
    base = "/admin/olaf_mcp/skillversion/"

    def admin_client(self, user):
        client = Client()
        client.force_login(user)
        return client

    def staff(self, email, *codenames):
        user = make_user(email, is_staff=True)
        user.user_permissions.set(
            Permission.objects.filter(content_type__app_label="olaf_mcp", codename__in=codenames)
        )
        return User_reload(user)

    def test_app_roles_get_no_admin_access(self):
        make_skill("admin-test", for_all=True)
        for user in (self.owner, self.admin, self.collaborator, self.participant, self.member):
            response = self.admin_client(user).get(self.base)
            self.assertEqual(response.status_code, 302, user.email)
            self.assertIn("/admin/login/", response["Location"])

    def test_staff_without_permissions_denied(self):
        staff = self.staff("bez.prav@example.invalid")
        self.assertEqual(self.admin_client(staff).get(self.base).status_code, 403)

    def test_editor_cannot_publish(self):
        editor = self.staff(
            "editor@example.invalid", "add_skillversion", "change_skillversion",
            "view_skillversion", "view_skill", "change_skill",
        )
        skill = Skill.objects.create(code="editor-skill")
        client = self.admin_client(editor)
        response = client.post(self.base + "add/", {
            "skill": skill.pk, "title": "Koncept", "description": "", "content": FAKE,
            "roles": ["organizer"],
        })
        self.assertEqual(response.status_code, 302, response.content[:500])
        draft = SkillVersion.objects.get(skill=skill)
        self.assertEqual((draft.number, draft.status, draft.created_by_id), (1, "draft", editor.pk))
        self.assertEqual(draft.roles, ["organizer"])
        page = client.get(self.base)
        self.assertNotContains(page, "publish_selected")
        client.post(self.base, {"action": "publish_selected", "_selected_action": [draft.pk]})
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        # Zapnutí/vypnutí skillu smí jen tvůrce s publikací.
        form = client.get(f"/admin/olaf_mcp/skill/{skill.pk}/change/")
        self.assertNotContains(form, 'name="is_active"')

    def test_publisher_publishes_and_rolls_back(self):
        publisher = self.staff(
            "vydavatel@example.invalid", "add_skillversion", "change_skillversion",
            "view_skillversion", "publish_skillversion", "view_skill",
        )
        skill, v1 = make_skill("vydani", for_all=True)
        v2 = skills.create_draft(skill, None, source=v1, content=f"{FAKE} vydani v2")
        client = self.admin_client(publisher)
        preview = client.post(self.base, {"action": "publish_selected", "_selected_action": [v2.pk]})
        self.assertContains(preview, "vydani v2")
        v2.refresh_from_db()
        self.assertEqual(v2.status, "draft")  # náhled ještě nepublikuje
        client.post(self.base, {
            "action": "publish_selected", "_selected_action": [v2.pk], "confirm": "yes",
            "fingerprint": preview.context["fingerprint"],
        })
        v2.refresh_from_db()
        self.assertEqual(v2.status, "published")
        self.assertEqual(v2.published_by_id, publisher.pk)
        self.assertIn("vydani v2", self.prompt_text(self.member, "vydani"))
        client.post(self.base, {"action": "rollback_to_selected", "_selected_action": [v1.pk]})
        self.assertIn(f"{FAKE} vydani v1", self.prompt_text(self.member, "vydani"))
        self.assertTrue(
            SkillChange.objects.filter(action="version.rolled_back", actor=publisher).exists()
        )

    def test_published_version_read_only_in_admin(self):
        superuser = make_user("super@example.invalid", is_staff=True, is_superuser=True)
        _skill, v1 = make_skill("jen-cteni", for_all=True)
        client = self.admin_client(superuser)
        client.post(f"{self.base}{v1.pk}/change/", {
            "title": "Přepsáno", "description": "", "content": "Přepsáno", "roles": [],
        })
        v1.refresh_from_db()
        self.assertEqual(v1.title, "Skill jen-cteni")
        self.assertEqual(client.post(f"{self.base}{v1.pk}/delete/", {"post": "yes"}).status_code, 403)
        self.assertTrue(SkillVersion.objects.filter(pk=v1.pk).exists())
        response = client.post(self.base, {
            "action": "delete_selected", "_selected_action": [v1.pk], "post": "yes",
        })
        self.assertIn(response.status_code, (200, 302, 403))
        self.assertTrue(SkillVersion.objects.filter(pk=v1.pk).exists())

    def test_publish_refused_if_draft_changed_after_review(self):
        publisher = self.staff(
            "kontrola@example.invalid", "change_skillversion", "view_skillversion",
            "publish_skillversion",
        )
        skill = Skill.objects.create(code="zmena-po-kontrole")
        draft = skills.create_draft(skill, None, title="T", content=FAKE, for_all_users=True)
        client = self.admin_client(publisher)
        preview = client.post(self.base, {"action": "publish_selected", "_selected_action": [draft.pk]})
        reviewed = preview.context["fingerprint"]
        SkillVersion.objects.filter(pk=draft.pk).update(content="Podstrčený fiktivní obsah")
        for fingerprint in (reviewed, "", "x" * 64):
            client.post(self.base, {
                "action": "publish_selected", "_selected_action": [draft.pk], "confirm": "yes",
                "fingerprint": fingerprint,
            })
            draft.refresh_from_db()
            self.assertEqual(draft.status, "draft")
        self.assertEqual(self.prompts(self.member), set())

    def test_editor_cannot_rollback_or_toggle(self):
        editor = self.staff(
            "editor2@example.invalid", "change_skillversion", "view_skillversion",
            "view_skill", "change_skill",
        )
        skill, v1 = make_skill("editor-navrat", for_all=True)
        v2 = skills.create_draft(skill, None, source=v1, content=f"{FAKE} v2")
        skills.publish(v2, None)
        client = self.admin_client(editor)
        client.post(self.base, {"action": "rollback_to_selected", "_selected_action": [v1.pk]})
        skill.refresh_from_db()
        self.assertEqual(skill.published_version_id, v2.pk)
        client.post(f"/admin/olaf_mcp/skill/{skill.pk}/change/", {
            "is_active": "", "versions-TOTAL_FORMS": "0", "versions-INITIAL_FORMS": "0",
        })
        skill.refresh_from_db()
        self.assertTrue(skill.is_active)

    def test_publisher_toggles_active_and_edits_are_logged(self):
        publisher = self.staff(
            "prepinac@example.invalid", "change_skill", "view_skill", "change_skillversion",
            "view_skillversion", "delete_skillversion", "add_skillversion",
            "publish_skillversion",
        )
        skill, v1 = make_skill("prepinac", for_all=True)
        client = self.admin_client(publisher)
        client.post(f"/admin/olaf_mcp/skill/{skill.pk}/change/", {
            "is_active": "", "versions-TOTAL_FORMS": "1", "versions-INITIAL_FORMS": "1",
            "versions-0-id": v1.pk, "versions-0-skill": skill.pk,
        })
        skill.refresh_from_db()
        self.assertFalse(skill.is_active)
        self.assertEqual(self.prompts(self.member), set())
        client.post(self.base, {"action": "new_draft_from_selected", "_selected_action": [v1.pk]})
        draft = SkillVersion.objects.get(skill=skill, number=2)
        self.assertEqual((draft.status, draft.content), ("draft", v1.content))
        client.post(f"{self.base}{draft.pk}/change/", {
            "title": "Upraveno", "description": "", "content": FAKE, "roles": ["organizer"],
        })
        draft.refresh_from_db()
        self.assertEqual(draft.title, "Upraveno")
        client.post(f"{self.base}{draft.pk}/delete/", {"post": "yes"})
        self.assertFalse(SkillVersion.objects.filter(pk=draft.pk).exists())
        actions = list(
            SkillChange.objects.filter(skill_code="prepinac").order_by("id")
            .values_list("action", "detail")
        )
        self.assertIn(("skill.deactivated", ""), actions)
        self.assertIn(("version.created", "z verze 1"), actions)
        self.assertIn(("version.updated", "title,description,content,roles,for_all_users"), actions)
        self.assertIn(("version.deleted", ""), actions)

    def test_admin_unavailable_when_mcp_disabled(self):
        superuser = make_user("su.vypnuto@example.invalid", is_staff=True, is_superuser=True)
        skill = Skill.objects.create(code="vypnute-mcp")
        draft = skills.create_draft(skill, None, title="T", content=FAKE, for_all_users=True)
        client = self.admin_client(superuser)
        with self.settings(MCP_ENABLED=False):
            index = client.get("/admin/")
            self.assertNotContains(index, "olaf_mcp/skill")
            for url in (self.base, self.base + "add/", f"{self.base}{draft.pk}/change/",
                        "/admin/olaf_mcp/skill/", "/admin/olaf_mcp/skill/add/",
                        "/admin/olaf_mcp/skillchange/"):
                self.assertEqual(client.get(url).status_code, 403, url)
            response = client.post(self.base, {
                "action": "publish_selected", "_selected_action": [draft.pk], "confirm": "yes",
                "fingerprint": draft.fingerprint(),
            })
            self.assertEqual(response.status_code, 403)
            client.post(f"{self.base}{draft.pk}/change/", {
                "title": "Změna", "description": "", "content": FAKE, "roles": [],
            })
        draft.refresh_from_db()
        self.assertEqual((draft.status, draft.title), ("draft", "T"))
        self.assertEqual(client.get(self.base).status_code, 200)  # po zapnutí opět dostupné

    def test_app_roles_have_no_skill_permissions(self):
        for user in (self.owner, self.admin, self.collaborator, self.participant, self.member,
                     self.outsider):
            fresh = User_reload(user)
            self.assertFalse(fresh.is_staff, user.email)
            self.assertFalse(
                any(fresh.has_perm(f"olaf_mcp.{codename}") for codename in (
                    "publish_skillversion", "add_skillversion", "change_skillversion",
                    "delete_skillversion", "add_skill", "change_skill", "view_skillversion",
                )),
                user.email,
            )

    def test_change_log_read_only(self):
        superuser = make_user("super2@example.invalid", is_staff=True, is_superuser=True)
        make_skill("log", for_all=True)
        client = self.admin_client(superuser)
        self.assertEqual(client.get("/admin/olaf_mcp/skillchange/").status_code, 200)
        self.assertEqual(client.get("/admin/olaf_mcp/skillchange/add/").status_code, 403)


def User_reload(user):  # oprávnění se kešují na instanci
    return type(user).objects.get(pk=user.pk)
