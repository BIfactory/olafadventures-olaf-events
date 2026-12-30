"""Společné MCP jádro: příslušnost nástrojů k doméně a uzamčený registr.

Negativní testy cest, kterými by se nástroj mohl dostat do registru nebo
k uživateli mimo doménu nasazení. Fiktivní doména a fiktivní uživatelé;
platí stejně v repozitáři Events i Training.
"""
from __future__ import annotations

import dataclasses
import importlib
import json
import os
import subprocess
import sys
from unittest import mock

from django.test import SimpleTestCase, override_settings

from olaf_mcp import domains, skills
from olaf_mcp import tools as mcp_tools
from olaf_mcp.domains import DomainConfigError
from olaf_mcp.models import Skill
from olaf_mcp.tests_mcp_domains import BOTH, CODE, CombinedBase, fake_domain
from olaf_mcp.tests_mcp_domains import tool as make


def _core(name="whoami", **extra):
    data = {"name": name, "title": name, "description": name, "required_scope": mcp_tools.READ_SCOPE,
            "handler": lambda ctx, args: {}, "domain": "core", "any_domain_read": True} | extra
    return mcp_tools.Tool(**data)


class ToolDomainDeclarationTests(SimpleTestCase):
    def test_domain_is_mandatory_and_must_exist(self):
        with self.assertRaises(ValueError):
            mcp_tools.Tool(name="x", title="x", description="x", required_scope="events:read",
                           handler=lambda c, a: {})
        with self.assertRaises(ValueError):
            make("x", "neexistuje:read", domain="neexistuje")

    def test_scope_must_belong_to_declared_domain(self):
        with fake_domain():
            for scope, writing, domain in (("events:read", False, CODE), (f"{CODE}:read", False, "events"),
                                           (f"{CODE}:read", True, CODE), ("events:write", True, CODE)):
                with self.subTest(scope=scope, domain=domain), self.assertRaises(ValueError):
                    make("x", scope, writing, domain)
            make("x", f"{CODE}:write", True)  # vlastní zápisový scope

    def test_core_tools_only_shared_reads(self):
        with self.assertRaises(ValueError):  # jen pevně dané nástroje jádra
            _core(name="jadro_x")
        with self.assertRaises(ValueError):
            _core(is_writing=True)
        with self.assertRaises(ValueError):
            _core(any_domain_read=False)
        with self.assertRaises(ValueError):
            make("x", "events:read", domain="events").__class__(
                name="x", title="x", description="x", required_scope="events:read",
                handler=lambda c, a: {}, domain="events", any_domain_read=True)

    def test_core_is_not_a_domain_code(self):
        with self.assertRaises(DomainConfigError):
            domains.get_domain("core")

    def test_skill_content_hook_must_point_into_domain_modules(self):
        for hook in ("tools:seal", "guide", "guide:"):
            bad = dataclasses.replace(domains.get_domain("events"), skill_content=hook)
            with self.subTest(hook=hook), mock.patch.dict(sys.modules, {"olaf_mcp.events_domain": mock.Mock(DOMAIN=bad)}), \
                    self.assertRaises(DomainConfigError):
                domains.get_domain("events")

    def test_skill_content_hook_must_exist_at_startup(self):
        bad = dataclasses.replace(domains.get_domain("events"), skill_content="guide:neexistuje")
        with mock.patch.dict(sys.modules, {"olaf_mcp.events_domain": mock.Mock(DOMAIN=bad)}), \
                self.assertRaises(DomainConfigError):
            domains.verify_registry()


class SealedRegistryTests(SimpleTestCase):
    """Registrace za běhu (pozdní import modulu, přímé volání register)."""

    def test_registry_is_sealed_after_startup(self):
        self.assertTrue(mcp_tools._sealed)
        before = dict(mcp_tools.REGISTRY)
        with self.assertRaises(RuntimeError):
            mcp_tools.register(_core())
        with fake_domain(), self.assertRaises(RuntimeError):
            mcp_tools.register(make(f"{CODE}_pozdni", f"{CODE}:read"))
        self.assertEqual(mcp_tools.REGISTRY, before)

    def test_late_import_of_unloaded_domain_module_cannot_register(self):
        # Modul domény importovaný až za běhu (dříve např. při doručení skillu).
        with fake_domain(), mock.patch.dict(sys.modules), self.assertRaises(RuntimeError):
            sys.modules.pop("olaf_mcp.fiktivni_tools", None)
            spec = importlib.machinery.ModuleSpec("olaf_mcp.fiktivni_tools", None)
            module = importlib.util.module_from_spec(spec)
            exec("from olaf_mcp import tools\n"
                 "from olaf_mcp.tests_mcp_domains import tool\n"
                 "tools.register(tool('fiktivni_pozdni', 'fiktivni:read'))", module.__dict__)
        self.assertNotIn("fiktivni_pozdni", mcp_tools.REGISTRY)

    def test_only_tool_instances(self):
        with mock.patch.object(mcp_tools, "_sealed", False), self.assertRaises(TypeError):
            mcp_tools.register(mock.Mock(name="x"))


class VerifyRegistryTests(SimpleTestCase):
    """Nástroj, který se do registru dostal mimo načtení své domény."""

    def test_current_registry_is_consistent(self):
        domains.verify_registry()

    def test_tool_of_unconfigured_domain_stops_startup(self):
        with fake_domain():
            stray = make(f"{CODE}_driv", f"{CODE}:read")
            with mock.patch.dict(mcp_tools.REGISTRY, {stray.name: stray}), self.assertRaises(DomainConfigError):
                domains.verify_registry()  # MCP_DOMAINS = jen events
            with override_settings(MCP_DOMAINS=BOTH), mock.patch.dict(mcp_tools.REGISTRY, {stray.name: stray}):
                domains.verify_registry()

    def test_events_tools_rejected_in_other_only_deployment(self):
        with fake_domain(), override_settings(MCP_DOMAINS=[CODE]), self.assertRaises(DomainConfigError):
            domains.verify_registry()

    def test_forged_core_tool_rejected(self):
        # Doménový nástroj vydávaný za společný (bez kontroly scope).
        forged = make("vydavany", "events:read", domain="events")
        object.__setattr__(forged, "domain", "core")
        object.__setattr__(forged, "any_domain_read", True)
        with mock.patch.dict(mcp_tools.REGISTRY, {forged.name: forged}), self.assertRaises(DomainConfigError):
            domains.verify_registry()

    def test_forged_tool_rejected(self):
        # Obejití __post_init__ (zmrazená třída přepsaná zvenku).
        forged = make("forged", "events:read", domain="events")
        object.__setattr__(forged, "required_scope", "events:write")
        object.__setattr__(forged, "is_writing", False)
        object.__setattr__(forged, "domain", "core")
        with mock.patch.dict(mcp_tools.REGISTRY, {forged.name: forged}), self.assertRaises(DomainConfigError):
            domains.verify_registry()

    def test_tool_registered_before_snapshot_is_not_hidden_from_check(self):
        # Nástroj cizí domény zaregistrovaný ještě před načtením domény.
        with fake_domain(), override_settings(MCP_DOMAINS=[CODE]):
            events_tool = mcp_tools.REGISTRY["list_events"]
            core = {n: t for n, t in mcp_tools.REGISTRY.items() if t.domain == "core"}
            with mock.patch.dict(mcp_tools.REGISTRY, core | {"list_events": events_tool}, clear=True), \
                    self.assertRaises(DomainConfigError):
                domains.verify_registry()


@override_settings(MCP_DOMAINS=BOTH)
class AvailabilityBindingTests(CombinedBase):
    def names(self, scope):
        return self.visible(scope)[0]

    def test_forged_core_tool_hidden(self):
        forged = make(f"{CODE}_jako_jadro", f"{CODE}:read")
        object.__setattr__(forged, "domain", "core")
        object.__setattr__(forged, "any_domain_read", True)
        with mock.patch.dict(mcp_tools.REGISTRY, {forged.name: forged}):
            self.assertNotIn(forged.name, self.names("events:read"))

    def test_forged_scope_mismatch_hidden(self):
        forged = make(f"{CODE}_falesny", f"{CODE}:read")
        object.__setattr__(forged, "required_scope", "events:read")  # scope jiné domény
        with mock.patch.dict(mcp_tools.REGISTRY, {forged.name: forged}):
            self.assertNotIn(forged.name, self.names("events:read fiktivni:read"))

    def test_unconfigured_domain_hidden_even_with_scope(self):
        own = make(f"{CODE}_cteni", f"{CODE}:read")
        with mock.patch.dict(mcp_tools.REGISTRY, {own.name: own}):
            self.assertIn(own.name, self.names("fiktivni:read"))
            with override_settings(MCP_DOMAINS=["events"]):
                self.assertNotIn(own.name, self.names("fiktivni:read events:read"))


class SkillContentHookTests(CombinedBase):
    """Obsah skillu upravuje jen hák jeho domény; jádro nezná modul průvodce."""

    def deliver(self, code, domain):
        skill = Skill.objects.create(code=code, domain=domain)
        version = skills.publish(skills.create_draft(skill, None, title=code, description="d",
                                                     content="Fiktivní obsah", roles=[], for_all_users=True), None)
        return skills.delivered_content(version)

    def test_core_does_not_import_guide(self):
        with open(skills.__file__, encoding="utf-8") as source:
            text = source.read()
        self.assertNotRegex(text, r"(from|import)\s+\.?(guide|events_)")

    def test_events_guide_skill_keeps_disclaimer(self):
        from olaf_mcp.guide import DISCLAIMER, GUIDE_SKILL_PREFIX

        self.assertTrue(self.deliver(f"{GUIDE_SKILL_PREFIX}a", "").startswith(DISCLAIMER))
        with override_settings(MCP_DOMAINS=BOTH):
            self.assertTrue(self.deliver(f"{GUIDE_SKILL_PREFIX}b", "events").startswith(DISCLAIMER))
            self.assertEqual(self.deliver("pro-fiktivni", CODE), "Fiktivní obsah")

    def test_other_domain_skill_without_events_hook(self):
        calls = []
        real = importlib.import_module

        def spy(name, package=None):
            calls.append(name)
            return real(name, package)

        with override_settings(MCP_DOMAINS=[CODE]), mock.patch("importlib.import_module", side_effect=spy):
            self.assertEqual(self.deliver("jen-fiktivni", ""), "Fiktivní obsah")
        self.assertFalse([c for c in calls if "guide" in c or "events_" in c], calls)


class StandaloneEventsProcessTests(SimpleTestCase):
    """Samostatné nasazení v odděleném procesu: registr po startu."""

    SCRIPT = (
        "import django, json; django.setup();"
        "from olaf_mcp import tools;"
        "print(json.dumps({'sealed': tools._sealed,"
        " 'domains': sorted({t.domain for t in tools.REGISTRY.values()})}))"
    )

    def run_process(self, domains_value):
        env = {k: v for k, v in os.environ.items() if k not in ("MCP_ENABLED", "MCP_DOMAINS")}
        # Platná veřejná adresa: s vypnutým DEBUG (CI) by start se zapnutým MCP jinak selhal.
        env |= {"MCP_ENABLED": "true", "MCP_DOMAINS": domains_value, "DJANGO_SETTINGS_MODULE": "olaf.settings",
                "API_PUBLIC_URL": "https://api.example.invalid"}
        result = subprocess.run([sys.executable, "-c", self.SCRIPT], env=env, capture_output=True, text=True,
                                timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_events_only(self):
        self.assertEqual(self.run_process("events"), {"sealed": True, "domains": ["core", "events"]})
