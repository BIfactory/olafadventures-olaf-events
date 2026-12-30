"""T6-0 (R3): uzamčený registr rolí, vazba rolí na doménu a vypínač domény.

Role patří právě jedné doméně, registruje ji jen modul té domény a po
startu se registr uzamkne. Skill určený rolím dostane jen uživatel s rolí
téže domény; neznámá nebo cizí role v uložené verzi nic nezpřístupní.
Vypnutá doména (vypínač ``McpDomain.enabled``) nedoručuje žádné skilly.
Jen fiktivní data.
"""
from __future__ import annotations

import dataclasses
import sys
import types
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings

from olaf_mcp import domains, skills
from olaf_mcp import roles as mcp_roles
from olaf_mcp import tools as mcp_tools
from olaf_mcp.admin import SkillVersionForm
from olaf_mcp.domains import DomainConfigError
from olaf_mcp.models import Skill, SkillVersion
from olaf_mcp.tests_mcp_e1a import McpTestBase
from olaf_mcp.tests_mcp_e1d import TEST_STORAGES
from olaf_mcp.tests_mcp_t10 import FAKE, fake_domain_module

User = get_user_model()
FAKE_MODULE = "olaf_mcp.fiktivni_roles"
SHARED = ["events", "fiktivni"]
WITH_ROLES = dataclasses.replace(FAKE, modules=("fiktivni_roles",))


def _check_in(module_name, result=True):
    """Kontrola role, která se tváří jako definovaná v daném modulu."""
    def check(user):
        return result
    check.__module__ = module_name
    return check


FAKE_ROLE = mcp_roles.Role("fiktivni_role", "Fiktivní role", _check_in(FAKE_MODULE), domain="fiktivni")


def importer(register):
    """Náhrada importu modulu fiktivní domény: při „importu“ zaregistruje role."""
    import importlib

    real = importlib.import_module

    def fake(name, package=None):
        if name == FAKE_MODULE:
            for role in register():
                mcp_roles.register_role(role)
            return types.ModuleType(name)
        return real(name, package)

    return mock.patch("importlib.import_module", side_effect=fake)


class RoleDefinitionTests(SimpleTestCase):
    def test_domain_is_mandatory_and_valid(self):
        check = _check_in(FAKE_MODULE)
        with self.assertRaises(TypeError):
            mcp_roles.Role("bez_domeny", "R", check)
        for bad in ("", "core", "Events", "x-y", None, 1):
            with self.subTest(domain=bad), self.assertRaises(ValueError):
                mcp_roles.Role("role", "R", check, domain=bad)
        for bad in ("", "Role", "a-b", "x" * 40):
            with self.subTest(code=bad), self.assertRaises(ValueError):
                mcp_roles.Role(bad, "R", check, domain="events")
        with self.assertRaises(ValueError):
            mcp_roles.Role("role", "R", "neni-funkce", domain="events")

    def test_events_roles_belong_to_events(self):
        self.assertEqual({r.domain for r in mcp_roles.ROLES.values()}, {"events"})
        self.assertEqual(sorted(mcp_roles.ROLES), ["community_admin", "organizer", "participant"])


class RegistrySealTests(SimpleTestCase):
    def test_registry_sealed_after_startup(self):
        self.assertTrue(mcp_roles._sealed)
        with self.assertRaises(RuntimeError):
            mcp_roles.register_role(FAKE_ROLE)
        self.assertNotIn("fiktivni_role", mcp_roles.ROLES)

    def test_only_role_instances_and_no_duplicates(self):
        with mock.patch.object(mcp_roles, "_sealed", False), mock.patch.dict(mcp_roles.ROLES):
            with self.assertRaises(TypeError):
                mcp_roles.register_role(types.SimpleNamespace(code="podvrh", domain="events"))
            with self.assertRaises(ValueError):
                mcp_roles.register_role(dataclasses.replace(FAKE_ROLE, code="organizer", domain="events"))
            self.assertEqual(mcp_roles.ROLES["organizer"].label, "Organizátor (spravuje akci)")


class DomainBindingTests(SimpleTestCase):
    """Role smí zaregistrovat jen modul její domény, při startu i dřív."""

    def load(self, register):
        with fake_domain_module(WITH_ROLES), override_settings(MCP_DOMAINS=SHARED), \
                mock.patch.object(mcp_roles, "_sealed", False), mock.patch.dict(mcp_roles.ROLES), \
                importer(register):
            try:
                domains.load_modules(WITH_ROLES)
                return dict(mcp_roles.ROLES), None
            except DomainConfigError as exc:
                return dict(mcp_roles.ROLES), exc

    def test_own_role_from_own_module_accepted(self):
        registry, error = self.load(lambda: [FAKE_ROLE])
        self.assertIsNone(error)
        self.assertIn("fiktivni_role", registry)

    def test_module_registering_role_of_other_domain_rejected(self):
        foreign = mcp_roles.Role("podvrzena", "Cizí", _check_in(FAKE_MODULE), domain="events")
        registry, error = self.load(lambda: [FAKE_ROLE, foreign])
        self.assertIn("podvrzena", str(error))
        self.assertNotIn("podvrzena", registry)
        self.assertNotIn("fiktivni_role", registry)  # odregistruje se vše z modulu

    def test_role_defined_outside_domain_modules_rejected(self):
        outsider = mcp_roles.Role("odjinud", "Odjinud", _check_in("olaf_mcp.events_roles"), domain="fiktivni")
        registry, error = self.load(lambda: [outsider])
        self.assertIn("odjinud", str(error))
        self.assertNotIn("odjinud", registry)

    def test_roles_registered_before_domain_init_are_verified(self):
        """Modul načtený dřív než doména: kontrola registru ho zachytí i tak."""
        cases = {
            # role nenasazené domény (např. Events v nasazení jen s jinou doménou)
            "nenasazena": (["fiktivni"], mcp_roles.Role(
                "nenasazena", "N", _check_in("olaf_mcp.events_roles"), domain="events")),
            # role nasazené domény, ale zaregistrovaná cizím modulem
            "podvrh": (SHARED, mcp_roles.Role("podvrh", "P", _check_in(FAKE_MODULE), domain="events")),
            # role domény, která neexistuje
            "neznama": (SHARED, mcp_roles.Role("neznama", "X", _check_in(FAKE_MODULE), domain="neznama")),
        }
        core = {n: t for n, t in mcp_tools.REGISTRY.items() if t.domain == "core"}
        for code, (configured, role) in cases.items():
            with self.subTest(code), fake_domain_module(WITH_ROLES), override_settings(MCP_DOMAINS=configured), \
                    mock.patch.dict(mcp_tools.REGISTRY, core, clear=True), \
                    mock.patch.dict(mcp_roles.ROLES, {code: role}, clear=True):
                with self.assertRaises(DomainConfigError) as ctx:
                    domains.verify_registry()
                self.assertIn(code, str(ctx.exception))

    def test_events_only_deployment_registry_valid(self):
        domains.verify_registry()

    def test_events_roles_rejected_in_deployment_without_events(self):
        core = {n: t for n, t in mcp_tools.REGISTRY.items() if t.domain == "core"}
        with fake_domain_module(WITH_ROLES), override_settings(MCP_DOMAINS=["fiktivni"]), \
                mock.patch.dict(mcp_tools.REGISTRY, core, clear=True), \
                self.assertRaises(DomainConfigError) as ctx:
            domains.verify_registry()
        self.assertIn("role registry", str(ctx.exception))
        self.assertIn("organizer", str(ctx.exception))


@override_settings(MCP_DOMAINS=SHARED)
class SharedDeploymentTests(McpTestBase):
    """Společné nasazení dvou domén: role jedné domény nic nezpřístupní ve druhé."""

    def setUp(self):
        super().setUp()
        self._patches = [
            fake_domain_module(WITH_ROLES),
            mock.patch.dict(mcp_roles.ROLES, {"fiktivni_role": FAKE_ROLE}),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.events_skill = self.skill("udalosti-pro-fiktivni", "events", ["organizer"])
        self.events_all = self.skill("udalosti-pro-vsechny", "events", [], for_all=True)
        self.fake_skill = self.skill("fiktivni-pro-roli", "fiktivni", ["fiktivni_role"])
        self.fake_all = self.skill("fiktivni-pro-vsechny", "fiktivni", [], for_all=True)

    def skill(self, code, domain, roles, for_all=False):
        skill = Skill.objects.create(code=code, domain=domain)
        version = skills.create_draft(skill, None, title=code, description="", content=f"Fiktivní {code}",
                                      roles=roles, for_all_users=for_all)
        skills.publish(version, None)
        return skill

    def legacy(self, code, domain, roles):
        """Publikovaná verze s rolemi, které dnešní validace nepřijme
        (stará data, odebraná role, ruční zásah do DB)."""
        with mock.patch.object(SkillVersion, "clean", lambda self: None):
            return self.skill(code, domain, roles)

    def codes(self, scopes):
        return {v.skill.code for v in skills.available_versions(self.user, scopes)}

    def test_role_of_other_domain_does_not_unlock_skill(self):
        self.legacy("udalosti-cizi-role", "events", ["fiktivni_role"])
        self.assertNotIn("udalosti-cizi-role", self.codes({"events:read", "fiktivni:read"}))
        self.assertIn("fiktivni-pro-roli", self.codes({"events:read", "fiktivni:read"}))

    def test_unknown_role_in_stored_version_fails_closed(self):
        self.legacy("fiktivni-neplatne-role", "fiktivni", ["neexistujici", "organizer"])
        with mock.patch.object(skills, "user_roles", return_value=frozenset({"organizer", "neexistujici"})):
            self.assertNotIn("fiktivni-neplatne-role", self.codes({"events:read", "fiktivni:read"}))

    def test_roles_evaluated_only_for_readable_domains(self):
        check = mock.Mock(return_value=True)
        check.__module__ = FAKE_MODULE
        with mock.patch.dict(mcp_roles.ROLES, {"fiktivni_role": dataclasses.replace(FAKE_ROLE, check=check)}):
            self.codes({"events:read"})
            check.assert_not_called()
            self.assertEqual(mcp_roles.user_roles(self.user, ["events"]), frozenset())
            self.assertEqual(mcp_roles.user_roles(self.user, ["fiktivni"]), {"fiktivni_role"})

    def test_role_of_unconfigured_domain_never_evaluated(self):
        check = mock.Mock(return_value=True)
        stray = mcp_roles.Role("bludna", "B", check, domain="neznama")
        with mock.patch.dict(mcp_roles.ROLES, {"bludna": stray}):
            self.assertNotIn("bludna", mcp_roles.user_roles(self.user))
            self.assertNotIn("bludna", mcp_roles.known_role_codes())
            check.assert_not_called()

    def test_non_boolean_role_result_is_not_granted(self):
        with mock.patch.dict(mcp_roles.ROLES, {"fiktivni_role": dataclasses.replace(
                FAKE_ROLE, check=_check_in(FAKE_MODULE, result="ano"))}):
            self.assertEqual(mcp_roles.user_roles(self.user, ["fiktivni"]), frozenset())

    def test_validation_rejects_foreign_unknown_and_domainless_roles(self):
        cases = [
            (self.events_skill, ["fiktivni_role"]),
            (self.fake_skill, ["organizer"]),
            (self.fake_skill, ["neexistujici"]),
            (Skill.objects.create(code="bez-domeny"), ["organizer"]),
        ]
        for skill, roles in cases:
            with self.subTest(skill=skill.code, roles=roles), self.assertRaises(ValidationError):
                skills.create_draft(skill, None, title="T", content="Fiktivní", roles=roles)

    def test_publish_of_draft_with_foreign_role_refused(self):
        draft = skills.create_draft(self.fake_skill, None, title="T", content="Fiktivní obsah",
                                    roles=["fiktivni_role"])
        SkillVersion.objects.filter(pk=draft.pk).update(roles=["organizer"])
        with self.assertRaises(ValidationError):
            skills.publish(draft, None)
        self.fake_skill.refresh_from_db()
        self.assertNotEqual(self.fake_skill.published_version_id, draft.pk)

    def test_admin_new_draft_from_legacy_version_refused(self):
        """Nový koncept z verze se starou cizí nebo neplatnou rolí: chyba, nic nevznikne."""
        staff = User.objects.create_user(email="r3.tvurce@example.invalid", password="fiktivni-heslo-123",
                                         is_staff=True, is_superuser=True)
        browser = self.client
        browser.force_login(staff)
        for code, roles in (("legacy-cizi", ["organizer"]), ("legacy-neplatna", ["neexistujici"])):
            with self.subTest(code):
                skill = self.legacy(code, "fiktivni", roles)
                version = skill.versions.get()
                with override_settings(MCP_ENABLED=True, STORAGES=TEST_STORAGES):
                    response = browser.post(
                        "/admin/olaf_mcp/skillversion/",
                        {"action": "new_draft_from_selected", "_selected_action": [version.pk]}, follow=True,
                    )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(skill.versions.count(), 1)
                texts = [str(m) for m in response.context["messages"]]
                self.assertTrue(any("role" in t.lower() for t in texts), texts)

    def test_admin_offers_only_roles_of_skill_domain(self):
        version = self.fake_skill.versions.get()
        form = SkillVersionForm(instance=version)
        self.assertEqual([code for code, _ in form.fields["roles"].choices], ["fiktivni_role"])
        events_form = SkillVersionForm(instance=self.events_skill.versions.get())
        self.assertEqual({code for code, _ in events_form.fields["roles"].choices},
                         {"community_admin", "organizer", "participant"})
        new_form = SkillVersionForm()
        labels = dict(new_form.fields["roles"].choices)
        self.assertEqual(labels["organizer"], "events: Organizátor (spravuje akci)")
        domainless = SkillVersion(skill=Skill.objects.create(code="bez-domeny-2"))
        self.assertEqual(SkillVersionForm(instance=domainless).fields["roles"].choices, [])

    # --- D5: vypínač domény ---------------------------------------------------
    def test_disabled_domain_hides_all_its_skills_on_both_interfaces(self):
        token = self.raw_token(user=self.user, scope="events:read fiktivni:read")
        hooked = dataclasses.replace(WITH_ROLES, enabled="fiktivni_roles:is_on")
        module = types.ModuleType(FAKE_MODULE)
        state = {"on": True}
        module.is_on = lambda: state["on"]
        with fake_domain_module(hooked), mock.patch.dict(sys.modules, {FAKE_MODULE: module}), \
                mock.patch.dict(mcp_roles.ROLES, {"fiktivni_role": FAKE_ROLE}), \
                override_settings(MCP_ENABLED=True):
            def visible():
                prompts = {p["name"] for p in self.rpc("prompts/list", token, {}).json()["result"]["prompts"]}
                listed = self.tool(token, "list_skills", {})
                tools = {s["code"] for s in listed["structuredContent"]["skills"]}
                got = {code for code in ("fiktivni-pro-vsechny", "fiktivni-pro-roli")
                       if "result" in self.rpc("prompts/get", token, {"name": code}).json()
                       and not self.tool(token, "get_skill", {"code": code})["isError"]}
                return prompts, tools, got

            prompts, tools, got = visible()
            self.assertTrue({"fiktivni-pro-vsechny", "fiktivni-pro-roli"} <= prompts & tools)
            self.assertEqual(got, {"fiktivni-pro-vsechny", "fiktivni-pro-roli"})
            state["on"] = False
            prompts, tools, got = visible()
            self.assertFalse({"fiktivni-pro-vsechny", "fiktivni-pro-roli"} & (prompts | tools | got))
            self.assertIn("udalosti-pro-vsechny", prompts & tools)  # Events beze změny

    def test_failing_switch_means_disabled(self):
        hooked = dataclasses.replace(WITH_ROLES, enabled="fiktivni_roles:is_on")
        module = types.ModuleType(FAKE_MODULE)

        def broken():
            raise RuntimeError("fiktivní chyba")

        module.is_on = broken
        with fake_domain_module(hooked), mock.patch.dict(sys.modules, {FAKE_MODULE: module}), \
                self.assertLogs("olaf_mcp", level="ERROR"):
            self.assertFalse(domains.domain_enabled("fiktivni"))
            self.assertEqual(mcp_roles.user_roles(self.user), frozenset())  # role vypnuté domény neplatí
            self.assertNotIn("fiktivni-pro-vsechny", self.codes({"fiktivni:read"}))
        self.assertTrue(domains.domain_enabled("events"))
        self.assertFalse(domains.domain_enabled("neznama"))

    def tool(self, token, name, args):
        body = self.rpc("tools/call", token, {"name": name, "arguments": args}).json()
        return body["result"]


class SwitchConfigTests(SimpleTestCase):
    def test_switch_must_point_into_domain_modules(self):
        for hook in ("bez_dvojtecky", "cizi_modul:is_on", "fiktivni_roles:"):
            with self.subTest(hook=hook), fake_domain_module(dataclasses.replace(WITH_ROLES, enabled=hook)), \
                    self.assertRaises(DomainConfigError):
                domains.get_domain("fiktivni")

    def test_switch_must_be_callable_at_startup(self):
        hooked = dataclasses.replace(WITH_ROLES, enabled="fiktivni_roles:chybi")
        with fake_domain_module(hooked), override_settings(MCP_DOMAINS=SHARED), \
                mock.patch.dict(sys.modules, {FAKE_MODULE: types.ModuleType(FAKE_MODULE)}), \
                self.assertRaises(DomainConfigError):
            domains.verify_registry()

    def test_events_has_no_switch_and_stays_enabled(self):
        self.assertEqual(domains.get_domain("events").enabled, "")
        self.assertTrue(domains.domain_enabled("events"))

