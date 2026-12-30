"""Společné MCP jádro: izolace domén, scope a skillů (kontrolní podmínky K1, K2).

Testy používají fiktivní doménu, takže platí stejně v repozitáři Events
i Training. Jen fiktivní uživatelé a klienti.
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings

from olaf_mcp import domains, skills
from olaf_mcp import tools as mcp_tools
from olaf_mcp.domains import DomainConfigError, McpDomain
from olaf_mcp.models import Skill
from olaf_mcp.tests_mcp_e1a import McpTestBase
from olaf_mcp.tests_mcp_e1d import make_skill

CODE = "fiktivni"
FAKE = McpDomain(
    code=CODE, title="OLAF Fiktivní", server_name="olaf-fiktivni",
    read_scope=f"{CODE}:read", write_scope=f"{CODE}:write",
    scope_labels={f"{CODE}:read": "Číst", f"{CODE}:write": "Psát"}, modules=(f"{CODE}_tools",),
)
BOTH = ["events", CODE]


def _handler(ctx, args):
    return {}


def fake_domain():
    return mock.patch.dict(sys.modules, {f"olaf_mcp.{CODE}_domain": types.SimpleNamespace(DOMAIN=FAKE)})


def tool(name, scope, writing=False, domain=CODE):
    return mcp_tools.Tool(name=name, title=name, description=name, required_scope=scope,
                          domain=domain, handler=_handler, is_writing=writing)


class K1ScopeIsolationTests(SimpleTestCase):
    def tearDown(self):
        for name in [n for n in mcp_tools.REGISTRY if n.startswith(f"{CODE}_")]:
            mcp_tools.REGISTRY.pop(name)

    def load(self, make_tools):
        real = __import__("importlib").import_module

        def fake_import(name, package=None):
            if name == f"olaf_mcp.{CODE}_tools":
                for item in make_tools():
                    mcp_tools.register(item)
                return types.ModuleType(name)
            return real(name, package)

        # Registr je po startu uzamčený; test simuluje načtení domény při startu.
        with fake_domain(), override_settings(MCP_DOMAINS=BOTH), \
                mock.patch.object(mcp_tools, "_sealed", False), \
                mock.patch("importlib.import_module", side_effect=fake_import):
            domains.load_modules(domains.get_domain(CODE))

    def test_own_scopes_accepted(self):
        self.load(lambda: [tool(f"{CODE}_cteni", f"{CODE}:read"), tool(f"{CODE}_zapis", f"{CODE}:write", True)])
        self.assertIn(f"{CODE}_cteni", mcp_tools.REGISTRY)
        self.assertIn(f"{CODE}_zapis", mcp_tools.REGISTRY)

    def test_foreign_scopes_rejected_and_rolled_back(self):
        cases = (("events:read", False, CODE), ("events:write", True, CODE), (f"{CODE}:read", True, CODE),
                 ("events:read", False, "events"), ("events:write", True, "events"))
        for scope, writing, domain in cases:
            with self.subTest(scope=scope, writing=writing, domain=domain), \
                    self.assertRaises((DomainConfigError, ValueError)):
                self.load(lambda s=scope, w=writing, d=domain: [tool(f"{CODE}_ok", f"{CODE}:read"),
                                                                tool(f"{CODE}_cizi", s, w, d)])
            self.assertNotIn(f"{CODE}_cizi", mcp_tools.REGISTRY)
            self.assertNotIn(f"{CODE}_ok", mcp_tools.REGISTRY)

    def test_unknown_domain_rejected_at_definition(self):
        with self.assertRaises(ValueError):
            tool(f"{CODE}_x", f"{CODE}:write", writing=True)

    def test_core_tools_are_read_only(self):
        for name, item in mcp_tools.REGISTRY.items():
            if item.any_domain_read:
                self.assertFalse(item.is_writing, name)
                self.assertEqual(item.domain, "core", name)


class CombinedBase(McpTestBase):
    def setUp(self):
        super().setUp()
        patcher = fake_domain()
        patcher.start()
        self.addCleanup(patcher.stop)

    def visible(self, scope):
        token = self.raw_token(user=self.user, scope=scope)
        tools = {t["name"] for t in self.rpc("tools/list", token).json()["result"]["tools"]}
        prompts = {p["name"] for p in self.rpc("prompts/list", token).json()["result"]["prompts"]}
        return tools, prompts

    def publish(self, code, domain):
        skill = Skill.objects.create(code=code, domain=domain)
        skills.publish(skills.create_draft(skill, None, title=code, description="d",
                                           content="Fiktivní obsah", roles=[], for_all_users=True), None)


@override_settings(MCP_DOMAINS=BOTH)
class K2CombinedDeploymentTests(CombinedBase):
    def setUp(self):
        super().setUp()
        self.publish("pro-events", "events")
        self.publish("pro-fiktivni", CODE)
        self.publish("bez-domeny", "")  # vzniklý dřív v nasazení s jedinou doménou

    def test_other_domain_token_sees_only_core_and_own_skills(self):
        tools, prompts = self.visible(f"{CODE}:read")
        self.assertEqual(tools, {"whoami", "list_skills", "get_skill"})
        self.assertEqual(prompts, {"pro-fiktivni"})

    def test_events_token(self):
        tools, prompts = self.visible("events:read")
        self.assertIn("get_event", tools)
        self.assertEqual(prompts, {"pro-events"})

    def test_both_scopes_never_get_empty_domain_skill(self):
        tools, prompts = self.visible(f"events:read {CODE}:read")
        self.assertEqual(prompts, {"pro-events", "pro-fiktivni"})

    def test_write_scope_alone_gives_nothing(self):
        self.assertEqual(self.visible(f"{CODE}:write"), (set(), set()))

    def test_get_skill_and_prompt_respect_domain(self):
        token = self.raw_token(user=self.user, scope=f"{CODE}:read")
        call = lambda code: self.rpc("tools/call", token, {"name": "get_skill", "arguments": {"code": code}}).json()  # noqa: E731
        self.assertFalse(call("pro-fiktivni")["result"].get("isError"))
        self.assertTrue(call("pro-events")["result"].get("isError"))
        self.assertTrue(call("bez-domeny")["result"].get("isError"))
        self.assertIn("error", self.rpc("prompts/get", token, {"name": "bez-domeny"}).json())

    def test_www_authenticate_lists_all_read_scopes(self):
        response = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertIn(f'scope="events:read {CODE}:read"', response["WWW-Authenticate"])

    def test_skill_domain_required_validated_and_immutable(self):
        for domain in ("", "neexistuje"):
            with self.subTest(domain=domain), self.assertRaises(ValidationError):
                Skill(code="nova", domain=domain).full_clean()
        skill = Skill.objects.get(code="pro-fiktivni")
        skill.domain = "events"
        with self.assertRaises(ValidationError):
            skill.save()


@override_settings(MCP_DOMAINS=[CODE])
class SingleOtherDomainTests(CombinedBase):
    def test_empty_domain_skill_belongs_to_the_only_domain(self):
        make_skill("vychozi", for_all=True)
        self.assertEqual(self.visible(f"{CODE}:read")[1], {"vychozi"})

    def test_tools_of_unconfigured_domain_hidden(self):
        self.assertEqual(self.visible("events:read"), (set(), set()))


class ExplicitDomainsRequiredTests(SimpleTestCase):
    """Zapnuté MCP bez výslovného MCP_DOMAINS nesmí vystavit výchozí doménu."""

    def run_settings(self, **env):
        environ = {k: v for k, v in os.environ.items() if k not in ("MCP_ENABLED", "MCP_DOMAINS")}
        environ.update(env)
        return subprocess.run(
            [sys.executable, "-c", "import olaf.settings"], env=environ,
            capture_output=True, text=True, timeout=60,
        )

    def test_enabled_without_domains_refuses_to_start(self):
        for value in (None, "", "  "):
            env = {"MCP_ENABLED": "true"} | ({} if value is None else {"MCP_DOMAINS": value})
            with self.subTest(value=value):
                result = self.run_settings(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("MCP_DOMAINS", result.stderr)

    def test_enabled_with_explicit_domain_or_disabled_starts(self):
        self.assertEqual(self.run_settings(MCP_ENABLED="true", MCP_DOMAINS="events").returncode, 0)
        self.assertEqual(self.run_settings().returncode, 0)
