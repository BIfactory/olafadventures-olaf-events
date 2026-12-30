"""Etapa MCP-T1-0: společné jádro odděleno od domény OLAF Events.

Chování Events se nesmí změnit; jádro nesmí mít pevné vazby na Events.
Jen fiktivní uživatelé a klienti.
"""
from __future__ import annotations

import dataclasses
import pathlib
import re
import sys
import types
from unittest import mock

from django.conf import settings
from django.template import Context, Template
from django.test import SimpleTestCase, override_settings

from olaf_mcp import domains
from olaf_mcp import roles as mcp_roles
from olaf_mcp import tools as mcp_tools
from olaf_mcp.domains import DomainConfigError, McpDomain
from olaf_mcp.tests_mcp_e1a import McpTestBase

EVENTS_SCOPES = {
    "events:read": "Číst data v OLAF Events",
    "events:write": "Zakládat a měnit data v OLAF Events",
}

# Stav registru Events ve výchozím commitu etapy (93ff45f): název -> (scope, zápis).
EVENTS_TOOLS = {
    "add_section": ("events:write", True),
    "apply_guide_suggestion": ("events:write", True),
    "cancel_event": ("events:write", True),
    "create_event": ("events:write", True),
    "get_event": ("events:read", False),
    "get_event_guide_context": ("events:read", False),
    "get_skill": ("events:read", False),
    "list_communities": ("events:read", False),
    "list_events": ("events:read", False),
    "list_registrations": ("events:read", False),
    "list_skills": ("events:read", False),
    "share_event": ("events:write", True),
    "update_event": ("events:write", True),
    "whoami": ("events:read", False),
}
EVENTS_ROLES = ['community_admin', 'organizer', 'participant']

FAKE = McpDomain(
    code="fiktivni",
    title="OLAF Fiktivní",
    server_name="olaf-fiktivni",
    read_scope="fiktivni:read",
    write_scope="fiktivni:write",
    scope_labels={"fiktivni:read": "Číst", "fiktivni:write": "Psát"},
)


def fake_domain_module(domain=FAKE, code="fiktivni"):
    module = types.ModuleType(f"olaf_mcp.{code}_domain")
    module.DOMAIN = domain
    return mock.patch.dict(sys.modules, {f"olaf_mcp.{code}_domain": module})


class DefaultsUnchangedTests(SimpleTestCase):
    def test_default_domain_and_oauth_scopes(self):
        self.assertEqual(settings.MCP_DOMAINS, ["events"])
        self.assertEqual(settings.OAUTH2_PROVIDER["SCOPES"], EVENTS_SCOPES)
        self.assertEqual(settings.OAUTH2_PROVIDER["DEFAULT_SCOPES"], ["events:read"])
        source = (pathlib.Path(settings.BASE_DIR) / "olaf" / "settings.py").read_text()
        self.assertIn('MCP_ENABLED = env.bool("MCP_ENABLED", default=False)', source)

    def test_core_scopes(self):
        self.assertEqual(mcp_tools.READ_SCOPE, "events:read")
        self.assertEqual(domains.write_scopes(), frozenset({"events:write"}))
        from olaf_mcp import skills

        self.assertEqual(skills.SKILL_SCOPE, "events:read")

    def test_events_tools_keep_their_scopes(self):
        reads = {n for n, t in mcp_tools.REGISTRY.items() if t.required_scope == "events:read"}
        writes = {n for n, t in mcp_tools.REGISTRY.items() if t.required_scope == "events:write"}
        self.assertEqual(reads | writes, set(mcp_tools.REGISTRY))
        self.assertTrue(all(mcp_tools.REGISTRY[n].is_writing for n in writes))
        self.assertIn("whoami", reads)
        self.assertIn("get_event_guide_context", reads)
        self.assertIn("apply_guide_suggestion", writes)

    def test_events_registry_golden(self):
        from olaf_mcp import roles

        self.assertEqual(
            {n: (t.required_scope, t.is_writing) for n, t in mcp_tools.REGISTRY.items()}, EVENTS_TOOLS
        )
        self.assertEqual(sorted(roles.ROLES), EVENTS_ROLES)
        self.assertEqual(settings.OAUTH2_PROVIDER["OAUTH2_PROTECTED_RESOURCE_NAME"], "OLAF Events")

    def test_server_info(self):
        from olaf_mcp import server

        self.assertEqual(server._server_info(), {"name": "olaf-events", "title": "OLAF Events", "version": "0.1.0"})


class CoreDecouplingTests(SimpleTestCase):
    CORE = ("tools.py", "server.py", "oauth.py", "skills.py", "roles.py", "apps.py", "audit.py",
            "approvals.py", "confirmations.py", "connections.py", "gate.py", "domains.py")

    def test_core_has_no_events_bindings(self):
        base = pathlib.Path(__file__).parent
        for name in self.CORE:
            source = (base / name).read_text()
            code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
            self.assertNotRegex(code, r"\"events:(read|write)\"", name)
            self.assertNotRegex(code, r"import .*events_(tools|write_tools|roles)|from \.events_|import .*\bguide\b", name)
            self.assertNotIn('"OLAF Events"', code, name)
        for template in (base / "templates").rglob("*.html"):
            self.assertNotIn("OLAF Events", template.read_text(), template)


class DomainConfigTests(SimpleTestCase):
    def test_invalid_codes_fail_closed(self):
        for code in ("", "Events", "../events", "events.x", "neexistuje", None, "a" * 40):
            with self.assertRaises(DomainConfigError, msg=code):
                domains.get_domain(code)

    def test_empty_or_duplicate_list_rejected(self):
        for codes in ([], ["events", "events"]):
            with self.assertRaises(DomainConfigError):
                domains.get_domains(codes)

    def test_module_must_match_code_and_label_scopes(self):
        with fake_domain_module(dataclasses.replace(FAKE, **{"code": "jiny"})), \
                self.assertRaises(DomainConfigError):
            domains.get_domain("fiktivni")
        broken = dataclasses.replace(FAKE, **{"scope_labels": {"fiktivni:read": "Číst"}})
        with fake_domain_module(broken), self.assertRaises(DomainConfigError):
            domains.get_domain("fiktivni")

    def test_domains_must_not_share_scopes(self):
        clash = dataclasses.replace(FAKE, **{"read_scope": "events:read",
                             "scope_labels": {"events:read": "x", "fiktivni:write": "y"}})
        with fake_domain_module(clash), self.assertRaises(DomainConfigError):
            domains.get_domains(["events", "fiktivni"])

    def test_two_domains_merge_scopes_primary_first(self):
        with fake_domain_module():
            config = domains.oauth_settings(["fiktivni", "events"])
            self.assertEqual(config["DEFAULT_SCOPES"], ["fiktivni:read"])
            self.assertEqual(set(config["SCOPES"]), {"fiktivni:read", "fiktivni:write", *EVENTS_SCOPES})
            with override_settings(MCP_DOMAINS=["events", "fiktivni"]):
                self.assertEqual(domains.primary().code, "events")
                self.assertEqual(domains.write_scopes(), frozenset({"events:write", "fiktivni:write"}))

    def test_writing_tool_requires_write_scope_of_its_domain(self):
        handler = lambda ctx, args: {}  # noqa: E731
        with self.assertRaises(ValueError):  # neznámá doména
            mcp_tools.Tool(name="t", title="t", description="t", required_scope="fiktivni:write",
                           domain="fiktivni", handler=handler, is_writing=True)
        with fake_domain_module():
            mcp_tools.Tool(name="t", title="t", description="t", required_scope="fiktivni:write",
                           domain="fiktivni", handler=handler, is_writing=True)
            with self.assertRaises(ValueError):
                mcp_tools.Tool(name="t", title="t", description="t", required_scope="fiktivni:read",
                               domain="fiktivni", handler=handler, is_writing=True)

    def test_ready_imports_only_configured_domain_modules(self):
        import importlib

        from django.apps import apps

        real, calls = importlib.import_module, []

        def fake(name, package=None):
            calls.append(name)
            if name == "olaf_mcp.fiktivni_tools":
                return types.ModuleType(name)
            return real(name, package)

        withmods = dataclasses.replace(FAKE, **{"modules": ("fiktivni_tools",)})
        core = {name: tool for name, tool in mcp_tools.REGISTRY.items() if tool.domain == "core"}
        with fake_domain_module(withmods), override_settings(MCP_DOMAINS=["fiktivni"]), \
                mock.patch.dict(mcp_tools.REGISTRY, core, clear=True), \
                mock.patch.dict(mcp_roles.ROLES, {}, clear=True), \
                mock.patch("importlib.import_module", side_effect=fake):
            apps.get_app_config("olaf_mcp").ready()
        self.assertIn("olaf_mcp.fiktivni_tools", calls)
        self.assertFalse(any(re.search(r"events_|guide", name) for name in calls), calls)


class BrandingTests(SimpleTestCase):
    def test_title_follows_primary_domain(self):
        template = Template("{% load olaf_mcp %}{% mcp_app_title %}")
        self.assertEqual(template.render(Context()), "OLAF Events")
        with fake_domain_module(), override_settings(MCP_DOMAINS=["fiktivni", "events"]):
            self.assertEqual(template.render(Context()), "OLAF Fiktivní")


class EventsProtocolUnchangedTests(McpTestBase):
    def test_initialize_and_consent_page(self):
        token = self.raw_token(user=self.user, scope="events:read")
        result = self.rpc("initialize", token, {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "t", "version": "1"}}).json()["result"]
        self.assertEqual(result["serverInfo"]["name"], "olaf-events")
        self.assertEqual(result["instructions"], "MCP server aplikace OLAF Events.")
        www = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertIn('scope="events:read"', www["WWW-Authenticate"])

    def test_tools_by_scope(self):
        read = self.raw_token(user=self.user, scope="events:read")
        both = self.raw_token(user=self.user, scope="events:read events:write")
        names = lambda tok: {t["name"] for t in self.rpc("tools/list", tok).json()["result"]["tools"]}  # noqa: E731
        self.assertIn("whoami", names(read))
        self.assertNotIn("apply_guide_suggestion", names(read))
        self.assertIn("apply_guide_suggestion", names(both))
