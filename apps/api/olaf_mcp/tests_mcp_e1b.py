"""Etapa MCP-E1b: registr nástrojů, validace, stránkování, audit, limity,
úklid, souhlas po jednotlivých scope a přehled připojených aplikací.

Jen fiktivní uživatelé, klienti a nástroje. Žádná doménová data.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from accounts.models import User
from olaf_mcp import cleanup, pagination, ratelimit
from olaf_mcp import tools as mcp_tools
from olaf_mcp.events_domain import WRITE_SCOPE as EVENTS_WRITE_SCOPE
from olaf_mcp.models import McpAuditEvent, McpClient, McpRateCounter
from olaf_mcp.tests_mcp_e1a import LOOPBACK_CB, RESOURCE, McpTestBase, pkce_pair
from olaf_mcp.validation import SchemaError, ValidationError, check_schema, validate

Kind = McpAuditEvent.Kind
# Pevný čas uprostřed minuty i hodiny: testy limitů nepřekročí hranici okna.
MID_WINDOW = datetime(2026, 12, 24, 12, 30, 30, tzinfo=UTC)


class FrozenWindowMixin:
    def setUp(self):
        super().setUp()
        patcher = mock.patch("olaf_mcp.ratelimit._now", return_value=MID_WINDOW)
        patcher.start()
        self.addCleanup(patcher.stop)


def make_tool(name="testovaci", **overrides) -> mcp_tools.Tool:
    data = {
        "name": name,
        "title": "Testovací nástroj",
        "description": "Fiktivní nástroj pro testy.",
        "required_scope": mcp_tools.READ_SCOPE,
        "domain": "events",
        "handler": lambda ctx, args: {"ok": True},
    }
    data.update(overrides)
    return mcp_tools.Tool(**data)


class SchemaTests(TestCase):
    def test_limits_are_mandatory(self):
        bad = [
            {"type": "object", "properties": {"q": {"type": "string"}}, "additionalProperties": False},
            {"type": "object", "properties": {"n": {"type": "integer", "minimum": 0}}, "additionalProperties": False},
            {"type": "object", "properties": {}},
            {
                "type": "object",
                "properties": {"a": {"type": "array", "items": {"type": "boolean"}}},
                "additionalProperties": False,
            },
            {"type": "object", "properties": {}, "additionalProperties": False, "$ref": "#/x"},
            {"type": "object", "required": ["chybi"], "properties": {}, "additionalProperties": False},
            {"type": "neznamy"},
        ]
        for schema in bad:
            with self.assertRaises(SchemaError, msg=schema):
                check_schema(schema)

    def test_tool_rejects_unbounded_schema(self):
        with self.assertRaises(SchemaError):
            make_tool(
                input_schema={
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "additionalProperties": False,
                }
            )

    def test_validate_reports_path_without_value(self):
        schema = {
            "type": "object",
            "properties": {
                "q": {"type": "string", "maxLength": 5, "pattern": "^[a-z]+$"},
                "n": {"type": "integer", "minimum": 1, "maximum": 3},
                "tags": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 3}},
                "mode": {"type": "string", "enum": ["a", "b"]},
            },
            "required": ["q"],
            "additionalProperties": False,
        }
        check_schema(schema)
        validate(schema, {"q": "abc", "n": 2, "tags": ["x"], "mode": "a"})
        cases = [
            ({}, "q"),
            ({"q": "tajnehodnota"}, "q"),
            ({"q": "ABC"}, "q"),
            ({"q": "a", "n": 9}, "n"),
            ({"q": "a", "n": True}, "n"),
            ({"q": "a", "n": 1.5}, "n"),
            ({"q": "a", "tags": ["a", "b", "c"]}, "tags"),
            ({"q": "a", "tags": ["dlouhy"]}, "tags[0]"),
            ({"q": "a", "mode": "c"}, "mode"),
            ({"q": "a", "navic": 1}, "arguments"),
        ]
        for value, path in cases:
            with self.assertRaises(ValidationError, msg=value) as ctx:
                validate(schema, value)
            self.assertEqual(ctx.exception.path, path)
            self.assertNotIn("tajnehodnota", str(ctx.exception))

    def test_registry_rejects_duplicates_and_injects_pagination(self):
        with mock.patch.object(mcp_tools, "_sealed", False), self.assertRaises(ValueError):
            mcp_tools.register(make_tool(name="whoami"))
        tool = make_tool(paginated=True, output_schema={"type": "object", "properties": {}})
        self.assertIn("cursor", tool.input_schema["properties"])
        self.assertEqual(tool.input_schema["properties"]["limit"]["maximum"], 50)
        self.assertIn("nextCursor", tool.output_schema["properties"])
        with self.assertRaises(ValueError):
            make_tool(
                paginated=True,
                input_schema={
                    "type": "object",
                    "properties": {"cursor": {"type": "string", "maxLength": 9}},
                    "additionalProperties": False,
                },
            )

    def test_cursor_is_bound_to_scope_and_user(self):
        cursor = pagination.encode_cursor("tool:a", 1, 20)
        self.assertEqual(pagination.decode_cursor(cursor, "tool:a", 1), 20)
        for scope_key, user_id, value in (
            ("tool:b", 1, cursor),
            ("tool:a", 2, cursor),
            ("tool:a", 1, cursor[:-1] + ("A" if cursor[-1] != "A" else "B")),
            ("tool:a", 1, "x" * 600),
        ):
            with self.assertRaises(pagination.InvalidCursor):
                pagination.decode_cursor(value, scope_key, user_id)


class ToolCallTests(McpTestBase):
    def setUp(self):
        super().setUp()
        self.token = self.raw_token(user=self.user, scope="events:read events:write")
        self.read_token = self.raw_token(user=self.user, scope="events:read")

    def with_tools(self, *tools):
        return mock.patch.dict(mcp_tools.REGISTRY, {tool.name: tool for tool in tools})

    def call(self, name, arguments=None, token=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.rpc("tools/call", token or self.token, params).json()

    def test_invalid_input_is_tool_error_and_audited(self):
        tool = make_tool(
            input_schema={
                "type": "object",
                "properties": {"q": {"type": "string", "maxLength": 3}},
                "required": ["q"],
                "additionalProperties": False,
            }
        )
        with self.with_tools(tool):
            body = self.call("testovaci", {"q": "tajny-dlouhy-text"})
        self.assertTrue(body["result"]["isError"])
        text = body["result"]["content"][0]["text"]
        self.assertIn("q", text)
        self.assertNotIn("tajny", text)
        event = McpAuditEvent.objects.get(kind=Kind.TOOL_READ)
        self.assertEqual((event.outcome, event.detail), ("error", "input_invalid"))

    def test_domain_permission_hides_tool(self):
        hidden = make_tool(name="jen_pro_staff", allowed=lambda ctx: ctx.user.is_staff)
        broken = make_tool(name="rozbity", allowed=mock.Mock(side_effect=RuntimeError("x")))
        with self.with_tools(hidden, broken):
            names = [t["name"] for t in self.rpc("tools/list", self.token).json()["result"]["tools"]]
            self.assertNotIn("jen_pro_staff", names)
            self.assertNotIn("rozbity", names)
            for name in ("jen_pro_staff", "rozbity"):
                self.assertEqual(self.call(name)["error"]["code"], -32602)
            self.user.is_staff = True
            self.user.save(update_fields=["is_staff"])
            self.assertFalse(self.call("jen_pro_staff")["result"]["isError"])

    def test_object_permission_and_tool_error(self):
        denied = make_tool(name="cizi", handler=lambda ctx, args: ctx.require(False))
        failing = make_tool(
            name="selhani",
            handler=mock.Mock(side_effect=mcp_tools.ToolError("Akce nyní nejde.", "busy")),
        )
        with self.with_tools(denied, failing):
            body = self.call("cizi")
            self.assertTrue(body["result"]["isError"])
            self.assertIn("oprávnění", body["result"]["content"][0]["text"])
            self.assertEqual(self.call("selhani")["result"]["content"][0]["text"], "Akce nyní nejde.")
        self.assertTrue(
            McpAuditEvent.objects.filter(tool="cizi", outcome="denied", detail="permission_denied").exists()
        )
        self.assertTrue(McpAuditEvent.objects.filter(tool="selhani", detail="busy").exists())

    def test_output_size_limit(self):
        big = make_tool(name="velky", handler=lambda ctx, args: {"x": "a" * 5000}, max_output_bytes=1000)
        with self.with_tools(big):
            body = self.call("velky")
        self.assertTrue(body["result"]["isError"])
        self.assertIn("stránkování", body["result"]["content"][0]["text"])
        self.assertTrue(McpAuditEvent.objects.filter(tool="velky", detail="output_too_large").exists())

    def test_output_schema_mismatch_is_internal_error(self):
        tool = make_tool(
            name="spatny_vystup",
            handler=lambda ctx, args: {"x": 1},
            output_schema={
                "type": "object",
                "properties": {"x": {"type": "string"}},
                "additionalProperties": False,
            },
        )
        with self.with_tools(tool), self.assertLogs("olaf_mcp", "ERROR"):
            body = self.call("spatny_vystup")
        self.assertEqual(body["error"]["code"], -32603)

    def test_paginated_tool(self):
        items = [{"i": i} for i in range(45)]

        def handler(ctx, args):
            page, next_cursor = ctx.paginate(items)
            return {"items": page, "nextCursor": next_cursor}

        tool = make_tool(
            name="seznam",
            paginated=True,
            handler=handler,
            output_schema={
                "type": "object",
                "properties": {"items": {"type": "array", "items": {"type": "object"}}},
                "additionalProperties": False,
            },
        )
        with self.with_tools(tool):
            first = self.call("seznam", {"limit": 20})["result"]["structuredContent"]
            self.assertEqual(len(first["items"]), 20)
            second = self.call("seznam", {"limit": 20, "cursor": first["nextCursor"]})["result"]
            self.assertEqual(second["structuredContent"]["items"][0], {"i": 20})
            third = self.call(
                "seznam", {"limit": 20, "cursor": second["structuredContent"]["nextCursor"]}
            )["result"]["structuredContent"]
            self.assertEqual(len(third["items"]), 5)
            self.assertIsNone(third["nextCursor"])
            self.assertTrue(self.call("seznam", {"limit": 51})["result"]["isError"])
            self.assertTrue(self.call("seznam", {"cursor": "podvrh"})["result"]["isError"])
            other = User.objects.create_user(email="jiny@example.invalid", password="fiktivni-heslo-2")
            other_token = self.raw_token(user=other)
            stolen = self.call("seznam", {"cursor": first["nextCursor"]}, token=other_token)
            self.assertTrue(stolen["result"]["isError"])

    def test_tools_list_pagination(self):
        many = [make_tool(name=f"n{i:02d}") for i in range(60)]
        with self.with_tools(*many):
            first = self.rpc("tools/list", self.token).json()["result"]
            self.assertEqual(len(first["tools"]), 50)
            second = self.rpc("tools/list", self.token, {"cursor": first["nextCursor"]}).json()["result"]
            self.assertEqual(len(second["tools"]), len(mcp_tools.REGISTRY) - 50)
            self.assertNotIn("nextCursor", second)
            bad = self.rpc("tools/list", self.token, {"cursor": "x"}).json()
            self.assertEqual(bad["error"]["code"], -32602)

    def test_read_and_write_calls_are_audited_without_payload(self):
        writer = make_tool(
            name="zapis",
            required_scope=EVENTS_WRITE_SCOPE,
            is_writing=True,
            input_schema={
                "type": "object",
                "properties": {"poznamka": {"type": "string", "maxLength": 100}},
                "additionalProperties": False,
            },
        )
        with self.with_tools(writer):
            self.call("whoami")
            self.call("zapis", {"poznamka": "fiktivni-obsah"})
            self.assertEqual(self.call("zapis", token=self.read_token)["error"]["code"], -32602)
        read = McpAuditEvent.objects.get(kind=Kind.TOOL_READ)
        write = McpAuditEvent.objects.get(kind=Kind.TOOL_WRITE)
        self.assertEqual((read.tool, read.outcome, read.user_id), ("whoami", "ok", self.user.pk))
        self.assertEqual(write.scopes, "events:read events:write")
        for event in McpAuditEvent.objects.all():
            dump = json.dumps(
                {f.name: str(getattr(event, f.name)) for f in McpAuditEvent._meta.fields}
            )
            self.assertNotIn("fiktivni-obsah", dump)
            self.assertNotIn(self.token, dump)
            self.assertNotIn("127.0.0.1", dump)

    def test_rejected_token_is_logged_not_audited(self):
        with self.assertLogs("olaf_mcp", "WARNING") as logs:
            self.assertEqual(self.rpc("ping", "neplatny-token").status_code, 401)
        self.assertNotIn("neplatny-token", "\n".join(logs.output))
        self.assertEqual(McpAuditEvent.objects.count(), 0)


class CallRateLimitTests(FrozenWindowMixin, McpTestBase):
    @override_settings(MCP_CALL_RATE_PER_MINUTE=2)
    def test_calls_limited_per_user_and_client(self):
        token = self.raw_token(user=self.user)
        self.assertEqual(self.rpc("ping", token).status_code, 200)
        self.assertEqual(self.rpc("ping", token).status_code, 200)
        for _ in range(3):
            limited = self.rpc("ping", token)
            self.assertEqual(limited.status_code, 429)
            self.assertTrue(limited["Retry-After"].isdigit())
        self.assertEqual(McpAuditEvent.objects.filter(kind=Kind.RATE_LIMITED).count(), 1)
        other = User.objects.create_user(email="druhy@example.invalid", password="fiktivni-heslo-3")
        self.assertEqual(self.rpc("ping", self.raw_token(user=other)).status_code, 200)

    @override_settings(MCP_CALL_RATE_PER_MINUTE=1)
    def test_unauthenticated_requests_do_not_consume_user_limit(self):
        token = self.raw_token(user=self.user)
        with self.assertLogs("olaf_mcp", "WARNING"):
            for _ in range(3):
                self.rpc("ping", "neplatny")
        self.assertFalse(McpRateCounter.objects.filter(key__startswith="call:").exists())
        self.assertEqual(self.rpc("ping", token).status_code, 200)

    def test_counter_is_atomic_upsert(self):
        for expected in (1, 2, 3):
            self.assertEqual(ratelimit.hit("test:klic", 10, 60).count, expected)
        self.assertEqual(McpRateCounter.objects.filter(key="test:klic").count(), 1)


class RegistrationLimitTests(FrozenWindowMixin, McpTestBase):
    def test_registration_creates_client_record_and_audit(self):
        client_id = self.register_ok()
        client = McpClient.objects.get(application__client_id=client_id)
        self.assertIsNone(client.last_used_at)
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.CLIENT_REGISTERED, client_id=client_id).exists())

    @override_settings(MCP_DCR_GLOBAL_PER_HOUR=2, MCP_DCR_RATE_PER_HOUR=10)
    def test_global_cap_across_addresses(self):
        for index in range(2):
            response = self.anon.post(
                "/oauth/register/",
                json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"}),
                content_type="application/json",
                REMOTE_ADDR=f"192.0.2.{index + 1}",
            )
            self.assertEqual(response.status_code, 201)
        response = self.anon.post(
            "/oauth/register/",
            json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"}),
            content_type="application/json",
            REMOTE_ADDR="192.0.2.99",
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(Application.objects.count(), 2)

    @override_settings(MCP_DCR_RATE_PER_HOUR=1)
    def test_forwarded_for_ignored_without_trusted_proxy(self):
        self.register_ok()
        response = self.anon.post(
            "/oauth/register/",
            json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )
        self.assertEqual(response.status_code, 429)

    @override_settings(MCP_DCR_RATE_PER_HOUR=1, MCP_TRUSTED_PROXY_HOPS=1)
    def test_trusted_proxy_hop_uses_client_address(self):
        body = json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"})
        for address in ("198.51.100.7", "198.51.100.8"):
            response = self.anon.post(
                "/oauth/register/",
                body,
                content_type="application/json",
                HTTP_X_FORWARDED_FOR=f"203.0.113.1, {address}",
            )
            self.assertEqual(response.status_code, 201)
        again = self.anon.post(
            "/oauth/register/",
            body,
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="203.0.113.9, 198.51.100.7",
        )
        self.assertEqual(again.status_code, 429)

    def test_counter_keys_do_not_store_ip(self):
        self.register_ok()
        keys = list(McpRateCounter.objects.values_list("key", flat=True))
        self.assertTrue(keys)
        self.assertFalse(any("127.0.0.1" in key for key in keys))

    @override_settings(MCP_TOKEN_RATE_PER_MINUTE=2)
    def test_token_endpoint_limited(self):
        for _ in range(2):
            self.assertEqual(self.anon.post("/oauth/token/", {"grant_type": "x"}).status_code, 400)
        response = self.anon.post("/oauth/token/", {"grant_type": "x"})
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)


class OAuthAuditTests(McpTestBase):
    def test_token_lifecycle_is_audited(self):
        tokens, client_id = self.issue_tokens()
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.CONSENT_GRANTED, user=self.user).exists())
        issued = McpAuditEvent.objects.get(kind=Kind.TOKEN_ISSUED)
        self.assertEqual((issued.client_id, issued.scopes), (client_id, "events:read"))
        self.assertIsNotNone(McpClient.objects.get(application__client_id=client_id).last_used_at)
        refreshed = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.TOKEN_REFRESHED).exists())
        reuse = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        self.assertEqual(reuse.status_code, 400)
        failed = McpAuditEvent.objects.get(kind=Kind.TOKEN_FAILED)
        self.assertEqual((failed.detail, failed.client_id), ("invalid_grant", client_id))
        # Opakované použití zrušilo celou rodinu: odvolání už nic neodvolá.
        self.assertEqual(self.rpc("ping", refreshed.json()["access_token"]).status_code, 401)
        live, live_client = self.issue_tokens()
        revoke = self.anon.post(
            "/oauth/revoke_token/", {"token": live["access_token"], "client_id": live_client}
        )
        self.assertEqual(revoke.status_code, 200)
        self.assertTrue(
            McpAuditEvent.objects.filter(kind=Kind.TOKEN_REVOKED, client_id=live_client).exists()
        )
        self.assertEqual(self.rpc("ping", live["access_token"]).status_code, 401)
        stored = json.dumps(list(McpAuditEvent.objects.values()), default=str)
        for secret in (tokens["access_token"], tokens["refresh_token"]):
            self.assertNotIn(secret, stored)

    def test_unknown_client_id_not_stored(self):
        self.anon.post("/oauth/token/", {"grant_type": "authorization_code", "client_id": "<podvrh>"})
        self.assertEqual(McpAuditEvent.objects.get(kind=Kind.TOKEN_FAILED).client_id, "")


class ScopeConsentTests(McpTestBase):
    def setUp(self):
        super().setUp()
        self.client_id = self.register_ok()
        self.verifier, self.challenge = pkce_pair()
        self.params = self.authorize_params(
            self.client_id, self.challenge, scope="events:read events:write"
        )

    def test_consent_page_offers_each_scope(self):
        page = self.logged_in_client().get("/oauth/authorize/", self.params)
        self.assertContains(page, 'name="scope_choice" value="events:read" checked')
        self.assertContains(page, 'name="scope_choice" value="events:write" checked')
        self.assertContains(page, "/oauth/connections/")

    def exchange(self, response):
        code = parse_qs(urlsplit(response["Location"]).query)["code"][0]
        return self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOOPBACK_CB,
                "client_id": self.client_id,
                "code_verifier": self.verifier,
                "resource": RESOURCE,
            },
        ).json()

    def test_user_can_grant_only_read(self):
        response = self.logged_in_client().post(
            "/oauth/authorize/", {**self.params, "allow": "Authorize", "scope_choice": ["events:read"]}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.exchange(response)["scope"], "events:read")
        self.assertEqual(McpAuditEvent.objects.get(kind=Kind.CONSENT_GRANTED).scopes, "events:read")

    def test_nothing_selected_or_unrequested_scope_rejected(self):
        browser = self.logged_in_client()
        empty = browser.post("/oauth/authorize/", {**self.params, "allow": "Authorize"})
        self.assertEqual(empty.status_code, 400)
        read_only = {**self.params, "scope": "events:read"}
        widened = browser.post(
            "/oauth/authorize/",
            {**read_only, "allow": "Authorize", "scope_choice": ["events:read", "events:write"]},
        )
        self.assertEqual(widened.status_code, 400)
        self.assertEqual(Grant.objects.count(), 0)

    def test_deny_is_audited(self):
        response = self.logged_in_client().post("/oauth/authorize/", self.params)
        self.assertIn("error=access_denied", response["Location"])
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.CONSENT_DENIED, outcome="denied").exists())


class ConnectionsTests(McpTestBase):
    def test_anonymous_gets_login_prompt_and_revokes_nothing(self):
        tokens, client_id = self.issue_tokens()
        app = Application.objects.get(client_id=client_id)
        response = self.anon.get("/oauth/connections/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "přihlaste")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        attempt = self.anon.post(f"/oauth/connections/{app.pk}/revoke/")
        self.assertContains(attempt, "přihlaste")
        self.assertEqual(self.rpc("ping", tokens["access_token"]).status_code, 200)
        self.assertFalse(McpAuditEvent.objects.filter(kind=Kind.CONNECTION_REVOKED).exists())

    def test_client_name_escaped_in_overview(self):
        self.issue_tokens(client_id=self.register_ok(client_name="<script>x</script>"))
        page = self.logged_in_client().get("/oauth/connections/")
        self.assertNotContains(page, "<script>x</script>")
        self.assertContains(page, "&lt;script&gt;")

    def test_revoking_one_app_keeps_others(self):
        first, first_id = self.issue_tokens()
        second, _ = self.issue_tokens()
        app = Application.objects.get(client_id=first_id)
        self.logged_in_client().post(f"/oauth/connections/{app.pk}/revoke/")
        self.assertEqual(self.rpc("ping", first["access_token"]).status_code, 401)
        self.assertEqual(self.rpc("ping", second["access_token"]).status_code, 200)

    def test_list_shows_only_own_connections(self):
        self.issue_tokens(scope="events:read events:write")
        other = User.objects.create_user(email="cizi@example.invalid", password="fiktivni-heslo-4")
        foreign_app = Application.objects.create(
            name="Cizí klient",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=LOOPBACK_CB,
        )
        AccessToken.objects.create(
            user=other,
            application=foreign_app,
            scope="events:read",
            expires=timezone.now() + timedelta(hours=1),
            resource=[RESOURCE],
            token_checksum="0" * 64,
        )
        page = self.logged_in_client().get("/oauth/connections/")
        self.assertContains(page, "Fiktivní MCP klient")
        self.assertContains(page, "Zakládat a měnit data")
        self.assertNotContains(page, "Cizí klient")

    def test_revoke_requires_csrf_and_cuts_access(self):
        tokens, client_id = self.issue_tokens()
        app = Application.objects.get(client_id=client_id)
        browser = self.logged_in_client(enforce_csrf=True)
        self.assertEqual(browser.post(f"/oauth/connections/{app.pk}/revoke/").status_code, 403)
        page = browser.get("/oauth/connections/")
        response = browser.post(
            f"/oauth/connections/{app.pk}/revoke/",
            {"csrfmiddlewaretoken": page.context["csrf_token"]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())
        self.assertFalse(RefreshToken.objects.filter(user=self.user, revoked__isnull=True).exists())
        self.assertEqual(self.rpc("ping", tokens["access_token"]).status_code, 401)
        refresh = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        self.assertEqual(refresh.status_code, 400)
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.CONNECTION_REVOKED, user=self.user).exists())
        self.assertContains(browser.get(response["Location"]), "byl odvolán")

    def test_cannot_revoke_foreign_or_unknown_connection(self):
        other = User.objects.create_user(email="jina@example.invalid", password="fiktivni-heslo-5")
        tokens, client_id = self.issue_tokens()
        app = Application.objects.get(client_id=client_id)
        foreign = Client()
        foreign.login(email=other.email, password="fiktivni-heslo-5")
        self.assertEqual(foreign.post(f"/oauth/connections/{app.pk}/revoke/").status_code, 404)
        self.assertEqual(foreign.post("/oauth/connections/999999/revoke/").status_code, 404)
        self.assertEqual(foreign.get(f"/oauth/connections/{app.pk}/revoke/").status_code, 405)
        self.assertEqual(self.rpc("ping", tokens["access_token"]).status_code, 200)

    @override_settings(MCP_ENABLED=False)
    def test_connections_gated(self):
        self.assertEqual(self.logged_in_client().get("/oauth/connections/").status_code, 404)


class CleanupTests(McpTestBase):
    def dcr_client(self, *, registered_hours_ago=0, last_used_days_ago=None) -> Application:
        client_id = self.register_ok()
        client = McpClient.objects.get(application__client_id=client_id)
        now = timezone.now()
        McpClient.objects.filter(pk=client.pk).update(
            registered_at=now - timedelta(hours=registered_hours_ago),
            last_used_at=None if last_used_days_ago is None else now - timedelta(days=last_used_days_ago),
        )
        return client.application

    def test_cleanup_deletes_only_unused_dcr_clients(self):
        stale = self.dcr_client(registered_hours_ago=48)
        fresh = self.dcr_client(registered_hours_ago=1)
        idle = self.dcr_client(registered_hours_ago=24 * 200, last_used_days_ago=120)
        recent = self.dcr_client(registered_hours_ago=24 * 200, last_used_days_ago=10)
        _tokens, active_id = self.issue_tokens()
        McpClient.objects.filter(application__client_id=active_id).update(
            registered_at=timezone.now() - timedelta(days=400),
            last_used_at=timezone.now() - timedelta(days=400),
        )
        admin_app = Application.objects.create(
            name="Admin aplikace",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=LOOPBACK_CB,
        )
        dry = cleanup.run(dry_run=True)
        self.assertEqual(dry.clients, 2)
        self.assertEqual(Application.objects.count(), 6)
        report = cleanup.run()
        self.assertEqual(report.clients, 2)
        remaining = set(Application.objects.values_list("pk", flat=True))
        self.assertNotIn(stale.pk, remaining)
        self.assertNotIn(idle.pk, remaining)
        for kept in (fresh, recent, admin_app):
            self.assertIn(kept.pk, remaining)
        self.assertTrue(Application.objects.filter(client_id=active_id).exists())
        self.assertEqual(McpAuditEvent.objects.filter(kind=Kind.CLIENT_DELETED).count(), 2)

    def test_cleanup_removes_expired_tokens_counters_and_old_audit(self):
        tokens, client_id = self.issue_tokens()
        # Refresh token zaniká 30 dní po vypršení svého access tokenu.
        AccessToken.objects.update(expires=timezone.now() - timedelta(days=31))
        McpRateCounter.objects.create(key="stary", window_start=timezone.now() - timedelta(days=3), count=1)
        old = McpAuditEvent.objects.create(kind=Kind.TOOL_READ)
        McpAuditEvent.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=400))
        out = StringIO()
        call_command("mcp_cleanup", stdout=out)
        self.assertFalse(AccessToken.objects.exists())
        self.assertFalse(RefreshToken.objects.exists())
        self.assertFalse(McpRateCounter.objects.filter(key="stary").exists())
        self.assertFalse(McpAuditEvent.objects.filter(pk=old.pk).exists())
        self.assertIn("Smazáno", out.getvalue())

    def test_dry_run_command_changes_nothing(self):
        self.dcr_client(registered_hours_ago=48)
        out = StringIO()
        call_command("mcp_cleanup", "--dry-run", stdout=out)
        self.assertIn("klienti=1", out.getvalue())
        self.assertEqual(McpClient.objects.count(), 1)


class HardeningE1bTests(FrozenWindowMixin, McpTestBase):
    """Negativní scénáře doplněné po revizi QA a bezpečnosti (E1b)."""

    def test_non_finite_and_deep_json_rejected(self):
        token = self.raw_token(user=self.user)
        for body in (
            '{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": NaN}}',
            '{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": Infinity}}',
            '{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": ' + "[" * 200000 + "]" * 200000 + "}",
        ):
            response = self.mcp(body, token=token)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["code"], -32700)
        deep = self.anon.post(
            "/oauth/register/", "[" * 8000 + "]" * 8000, content_type="application/json"
        )
        self.assertEqual(deep.status_code, 400)

    def test_validator_type_strictness(self):
        schema = {"type": "object", "properties": {"m": {"type": "integer", "enum": [1, 2]}},
                  "additionalProperties": False}
        with self.assertRaises(ValidationError):
            validate(schema, {"m": True})
        with self.assertRaises(ValidationError):
            validate({"type": "number", "minimum": 0, "maximum": 1}, float("nan"))
        unique = {"type": "array", "maxItems": 5, "uniqueItems": True, "items": {"type": "object"}}
        with self.assertRaises(ValidationError):
            validate(unique, [{"a": 1, "b": 2}, {"b": 2, "a": 1}])

    def test_cursor_expiry_and_offset_cap(self):
        cursor = pagination.encode_cursor("tool:a", 1, 20)
        later = timezone.now().timestamp() + 3601
        with (
            mock.patch("django.core.signing.time.time", return_value=later),
            self.assertRaises(pagination.InvalidCursor),
        ):
            pagination.decode_cursor(cursor, "tool:a", 1)
        too_far = pagination.encode_cursor("tool:a", 1, pagination.MAX_OFFSET + 1)
        with self.assertRaises(pagination.InvalidCursor):
            pagination.decode_cursor(too_far, "tool:a", 1)

    def test_client_ip_parsing(self):
        from django.test import RequestFactory

        factory = RequestFactory()
        cases = [
            (0, {"REMOTE_ADDR": "198.51.100.7", "HTTP_X_FORWARDED_FOR": "203.0.113.1"}, "198.51.100.7"),
            (1, {"REMOTE_ADDR": "10.0.0.1", "HTTP_X_FORWARDED_FOR": "198.51.100.7:4711"}, "198.51.100.7"),
            (1, {"REMOTE_ADDR": "10.0.0.1", "HTTP_X_FORWARDED_FOR": "[2001:db8::1]:443"}, "2001:db8::/64"),
            (1, {"REMOTE_ADDR": "10.0.0.1", "HTTP_X_FORWARDED_FOR": "nesmysl"}, "10.0.0.1"),
            (2, {"REMOTE_ADDR": "10.0.0.1", "HTTP_X_FORWARDED_FOR": "198.51.100.7"}, "10.0.0.1"),
            (0, {"REMOTE_ADDR": "2001:db8:1:2:aaaa::1"}, "2001:db8:1:2::/64"),
            (0, {"REMOTE_ADDR": "::ffff:198.51.100.9"}, "198.51.100.9"),
        ]
        for hops, meta, expected in cases:
            with override_settings(MCP_TRUSTED_PROXY_HOPS=hops):
                request = factory.get("/", **meta)
                self.assertEqual(ratelimit.client_ip(request), expected, (hops, meta))

    @override_settings(MCP_DCR_RATE_PER_HOUR=1)
    def test_ipv6_neighbours_share_limit(self):
        body = json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"})
        first = self.anon.post("/oauth/register/", body, content_type="application/json",
                               REMOTE_ADDR="2001:db8::1")
        second = self.anon.post("/oauth/register/", body, content_type="application/json",
                                REMOTE_ADDR="2001:db8::2")
        self.assertEqual((first.status_code, second.status_code), (201, 429))

    @override_settings(MCP_DCR_GLOBAL_PER_HOUR=1)
    def test_exhausted_global_cap_audited_once(self):
        self.register_ok()
        for index in range(4):
            response = self.anon.post(
                "/oauth/register/",
                json.dumps({"redirect_uris": [LOOPBACK_CB], "token_endpoint_auth_method": "none"}),
                content_type="application/json",
                REMOTE_ADDR=f"192.0.2.{index + 10}",
            )
            self.assertEqual(response.status_code, 429)
        self.assertLessEqual(McpAuditEvent.objects.filter(kind=Kind.RATE_LIMITED).count(), 1)

    @override_settings(MCP_DCR_RATE_PER_HOUR=1)
    def test_invalid_registration_not_counted(self):
        for _ in range(3):
            self.assertEqual(self.register(grant_types=["password"]).status_code, 400)
        self.register_ok()

    def test_failed_token_audit_is_sampled(self):
        for _ in range(12):
            self.anon.post("/oauth/token/", {"grant_type": "authorization_code", "code": "x"})
        self.assertEqual(McpAuditEvent.objects.filter(kind=Kind.TOKEN_FAILED).count(), 5)

    def test_revoke_of_unknown_token_not_audited(self):
        client_id = self.register_ok()
        response = self.anon.post(
            "/oauth/revoke_token/", {"token": "neexistuje", "client_id": client_id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(McpAuditEvent.objects.filter(kind=Kind.TOKEN_REVOKED).exists())

    @override_settings(MCP_TOKEN_RATE_PER_MINUTE=1)
    def test_revoke_endpoint_limited(self):
        self.anon.post("/oauth/revoke_token/", {"token": "x"})
        self.assertEqual(self.anon.post("/oauth/revoke_token/", {"token": "x"}).status_code, 429)

    @override_settings(MCP_AUTH_FAILURE_RATE_PER_MINUTE=3)
    def test_rejected_tokens_limited_and_log_sampled(self):
        with self.assertLogs("olaf_mcp", "WARNING") as logs:
            codes = [self.rpc("ping", f"spatny-{i}").status_code for i in range(8)]
        self.assertEqual(codes[:3], [401, 401, 401])
        self.assertEqual(set(codes[3:]), {429})
        self.assertEqual(len(logs.output), 5)
        self.assertEqual(self.rpc("ping", self.raw_token(user=self.user)).status_code, 200)

    def test_consent_allow_false_is_denial(self):
        client_id = self.register_ok()
        _verifier, challenge = pkce_pair()
        params = self.authorize_params(client_id, challenge)
        response = self.logged_in_client().post(
            "/oauth/authorize/", {**params, "allow": "false", "scope_choice": ["events:read"]}
        )
        self.assertIn("error=access_denied", response["Location"])
        self.assertTrue(McpAuditEvent.objects.filter(kind=Kind.CONSENT_DENIED).exists())

    def test_audit_failure_does_not_break_tool_call(self):
        from django.db import DatabaseError

        token = self.raw_token(user=self.user)
        with mock.patch.object(
            McpAuditEvent.objects, "create", side_effect=DatabaseError("x")
        ), self.assertLogs("olaf_mcp", "ERROR"):
            body = self.rpc("tools/call", token, {"name": "whoami"}).json()
        self.assertFalse(body["result"]["isError"])

    def test_cleanup_keeps_client_with_grant_only(self):
        client_id = self.register_ok()
        app = Application.objects.get(client_id=client_id)
        McpClient.objects.filter(application=app).update(
            registered_at=timezone.now() - timedelta(days=5)
        )
        Grant.objects.create(
            user=self.user,
            application=app,
            code="fiktivni-kod",
            expires=timezone.now() + timedelta(minutes=1),
            redirect_uri=LOOPBACK_CB,
            scope="events:read",
            code_challenge="x" * 43,
            code_challenge_method="S256",
        )
        cleanup.run()
        self.assertTrue(Application.objects.filter(pk=app.pk).exists())

    def test_celery_task_runs_cleanup(self):
        from olaf_mcp.tasks import mcp_cleanup

        self.assertEqual(set(mcp_cleanup()), {"clients", "rate_counters", "audit_events"})
