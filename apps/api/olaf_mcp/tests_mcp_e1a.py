"""Etapa MCP-E1a: vypínač, OAuth (DCR, PKCE, tokeny), metadata a /mcp.

Jen fiktivní uživatelé a klienti. Žádná doménová data.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import (
    AccessToken,
    Application,
    Grant,
    RefreshToken,
    set_token_value,
)

from accounts.models import User
from olaf_mcp import tools as mcp_tools
from olaf_mcp.oauth import is_allowed_redirect_uri

RESOURCE = settings.MCP_RESOURCE_URL
LOOPBACK_CB = "http://127.0.0.1:43123/callback"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    return verifier, challenge


@override_settings(MCP_ENABLED=True)
class McpTestBase(TestCase):
    password = "fiktivni-heslo-123"

    def setUp(self):
        self.user = User.objects.create_user(
            email="mcp.tester@example.invalid",
            password=self.password,
            first_name="Testovací",
            last_name="Uživatel",
        )
        self.anon = Client()

    # --- helpers -------------------------------------------------------
    def register(self, client=None, **overrides) -> dict:
        body = {
            "client_name": "Fiktivní MCP klient",
            "redirect_uris": [LOOPBACK_CB],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        body.update(overrides)
        return (client or self.anon).post(
            "/oauth/register/", json.dumps(body), content_type="application/json"
        )

    def register_ok(self, **overrides) -> str:
        response = self.register(**overrides)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["client_id"]

    def authorize_params(self, client_id, challenge, **overrides) -> dict:
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": LOOPBACK_CB,
            "scope": "events:read",
            "state": "stav-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
        }
        params.update(overrides)
        return params

    def logged_in_client(self, enforce_csrf=False) -> Client:
        client = Client(enforce_csrf_checks=enforce_csrf)
        client.login(email=self.user.email, password=self.password)
        return client

    def obtain_code(self, client_id, challenge, browser=None, **overrides) -> str | None:
        browser = browser or self.logged_in_client()
        params = self.authorize_params(client_id, challenge, **overrides)
        response = browser.post("/oauth/authorize/", {**params, "allow": "Authorize", "scope_choice": params["scope"].split()})
        if response.status_code != 302:
            return None
        query = parse_qs(urlsplit(response["Location"]).query)
        return query.get("code", [None])[0]

    def issue_tokens(self, scope="events:read", client_id=None) -> tuple[dict, str]:
        client_id = client_id or self.register_ok()
        verifier, challenge = pkce_pair()
        code = self.obtain_code(client_id, challenge, scope=scope)
        self.assertIsNotNone(code)
        response = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOOPBACK_CB,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": RESOURCE,
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), client_id

    def mcp(self, payload, token=None, **headers):
        extra = {"HTTP_ACCEPT": "application/json, text/event-stream"}
        if token is not None:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        for key, value in headers.items():
            extra[key] = value
        body = payload if isinstance(payload, str | bytes) else json.dumps(payload)
        content_type = extra.pop("content_type", "application/json")
        return self.anon.post("/mcp", body, content_type=content_type, **extra)

    def rpc(self, method, token, params=None, request_id=1):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        return self.mcp(message, token=token)

    def raw_token(self, *, user=None, resource=None, scope="events:read", expires_in=3600):
        app = Application.objects.create(
            name="DB klient",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=LOOPBACK_CB,
        )
        raw = secrets.token_urlsafe(32)
        token = AccessToken(
            user=user,
            application=app,
            scope=scope,
            expires=timezone.now() + timedelta(seconds=expires_in),
            resource=[RESOURCE] if resource is None else resource,
        )
        set_token_value(token, raw)
        token.save()
        return raw


@override_settings(MCP_ENABLED=False)
class GateTests(TestCase):
    def test_all_mcp_and_oauth_paths_are_404_when_disabled(self):
        client = Client()
        for path in (
            "/mcp",
            "/oauth/authorize/",
            "/oauth/token/",
            "/oauth/register/",
            "/oauth/revoke_token/",
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            self.assertEqual(client.get(path).status_code, 404, path)
            self.assertEqual(client.post(path).status_code, 404, path)

    def test_existing_endpoints_unaffected(self):
        self.assertEqual(Client().get("/healthz").status_code, 200)

    def test_default_setting_is_disabled(self):
        from olaf import settings as project_settings

        self.assertFalse(project_settings.MCP_ENABLED)


class MetadataTests(McpTestBase):
    def test_authorization_server_metadata(self):
        data = self.anon.get("/.well-known/oauth-authorization-server").json()
        base = settings.API_PUBLIC_URL.rstrip("/")
        self.assertEqual(data["issuer"], base)
        self.assertTrue(data["authorization_endpoint"].endswith("/oauth/authorize/"))
        self.assertTrue(data["token_endpoint"].endswith("/oauth/token/"))
        self.assertTrue(data["registration_endpoint"].endswith("/oauth/register/"))
        self.assertTrue(data["revocation_endpoint"].endswith("/oauth/revoke_token/"))
        self.assertEqual(data["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(data["response_types_supported"], ["code"])
        self.assertEqual(
            sorted(data["grant_types_supported"]), ["authorization_code", "refresh_token"]
        )
        self.assertEqual(sorted(data["scopes_supported"]), ["events:read", "events:write"])
        for absent in ("introspection_endpoint", "device_authorization_endpoint", "jwks_uri"):
            self.assertNotIn(absent, data)

    def test_protected_resource_metadata(self):
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            data = self.anon.get(path).json()
            self.assertEqual(data["resource"], RESOURCE)
            self.assertEqual(data["authorization_servers"], [settings.API_PUBLIC_URL.rstrip("/")])
            self.assertEqual(sorted(data["scopes_supported"]), ["events:read", "events:write"])

    def test_unexposed_library_endpoints_do_not_exist(self):
        for path in (
            "/oauth/applications/",
            "/oauth/authorized_tokens/",
            "/oauth/introspect/",
            "/oauth/device-authorization/",
            "/oauth/userinfo/",
            "/.well-known/openid-configuration",
        ):
            self.assertEqual(self.anon.get(path).status_code, 404, path)


class RegistrationTests(McpTestBase):
    def test_public_client_registration(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["redirect_uris"], [LOOPBACK_CB])
        self.assertEqual(data["token_endpoint_auth_method"], "none")
        self.assertNotIn("registration_access_token", data)
        self.assertNotIn("registration_client_uri", data)
        self.assertNotIn("client_secret", data)
        self.assertEqual(response["Cache-Control"], "no-store")
        app = Application.objects.get(client_id=data["client_id"])
        self.assertIsNone(app.user)
        self.assertEqual(app.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE)

    def test_confidential_client_gets_secret_once_and_it_is_hashed(self):
        response = self.register(
            token_endpoint_auth_method="client_secret_basic",
            redirect_uris=["https://klient.example.invalid/cb"],
        )
        self.assertEqual(response.status_code, 201)
        secret = response.json()["client_secret"]
        app = Application.objects.get(client_id=response.json()["client_id"])
        self.assertNotEqual(app.client_secret, secret)

    def test_rejected_metadata(self):
        cases = {
            "client_credentials": {"grant_types": ["client_credentials"]},
            "password": {"grant_types": ["password"]},
            "implicit": {"grant_types": ["implicit"]},
            "mixed grants": {"grant_types": ["authorization_code", "client_credentials"]},
            "refresh only": {"grant_types": ["refresh_token"]},
            "token response": {"response_types": ["token"]},
            "auth method": {"token_endpoint_auth_method": "private_key_jwt"},
            "http non loopback": {"redirect_uris": ["http://klient.example.invalid/cb"]},
            "localhost name": {"redirect_uris": ["http://localhost:8080/cb"]},
            "fragment": {"redirect_uris": ["https://klient.example.invalid/cb#x"]},
            "userinfo": {"redirect_uris": ["https://user@klient.example.invalid/cb"]},
            "wildcard": {"redirect_uris": ["https://*.example.invalid/cb"]},
            "custom scheme": {"redirect_uris": ["javascript:alert(1)"]},
            "no uris": {"redirect_uris": []},
            "too many uris": {
                "redirect_uris": [f"https://klient.example.invalid/{i}" for i in range(6)]
            },
            "long uri": {"redirect_uris": ["https://klient.example.invalid/" + "a" * 600]},
            "long name": {"client_name": "x" * 101},
            "control chars": {"client_name": "Klient\nOLAF"},
        }
        for label, overrides in cases.items():
            response = self.register(**overrides)
            self.assertEqual(response.status_code, 400, label)
            self.assertEqual(response.json()["error"], "invalid_client_metadata", label)
        self.assertEqual(Application.objects.count(), 0)

    def test_loopback_ipv6_and_https_accepted(self):
        self.register_ok(redirect_uris=["http://[::1]:5000/cb", "https://klient.example.invalid/cb"])

    def test_requires_json_content_type(self):
        response = self.anon.post(
            "/oauth/register/",
            json.dumps({"redirect_uris": [LOOPBACK_CB]}),
            content_type="text/plain",
        )
        self.assertEqual(response.status_code, 415)

    def test_invalid_json(self):
        response = self.anon.post("/oauth/register/", "{", content_type="application/json")
        self.assertEqual(response.status_code, 400)

    @override_settings(MCP_DCR_RATE_PER_HOUR=2)
    def test_rate_limit_per_ip(self):
        self.register_ok()
        self.register_ok()
        response = self.register()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(Application.objects.count(), 2)

    def test_logged_in_browser_does_not_become_client_owner(self):
        browser = self.logged_in_client()
        response = self.register(client=browser)
        self.assertEqual(response.status_code, 201)
        client_id = response.json()["client_id"]
        self.assertIsNone(Application.objects.get(client_id=client_id).user)

    def test_registration_management_not_exposed(self):
        client_id = self.register_ok()
        for method in ("get", "put", "delete"):
            response = getattr(self.anon, method)(f"/oauth/register/{client_id}/")
            self.assertEqual(response.status_code, 404, method)

    def test_redirect_uri_helper(self):
        self.assertTrue(is_allowed_redirect_uri("https://a.example.invalid/cb"))
        self.assertTrue(is_allowed_redirect_uri("http://127.0.0.1/cb"))
        self.assertFalse(is_allowed_redirect_uri("http://127.0.0.2/cb"))
        self.assertFalse(is_allowed_redirect_uri("https://a.example.invalid/c b"))
        self.assertFalse(is_allowed_redirect_uri(None))


class AuthorizationTests(McpTestBase):
    def setUp(self):
        super().setUp()
        self.client_id = self.register_ok()
        self.verifier, self.challenge = pkce_pair()

    def assert_hardened(self, response):
        self.assertEqual(response["Content-Security-Policy"], "frame-ancestors 'none'")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_anonymous_user_gets_login_prompt_without_redirect(self):
        response = self.anon.get(
            "/oauth/authorize/", self.authorize_params(self.client_id, self.challenge)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nejdřív se přihlaste")
        self.assertContains(response, f"{settings.FRONTEND_URL.rstrip('/')}/login")
        self.assert_hardened(response)
        self.assertEqual(Grant.objects.count(), 0)

    def test_resource_is_required_and_must_match(self):
        browser = self.logged_in_client()
        for resource in ("", "https://jiny.example.invalid/mcp", RESOURCE + "/x"):
            params = self.authorize_params(self.client_id, self.challenge, resource=resource)
            response = browser.get("/oauth/authorize/", params)
            self.assertEqual(response.status_code, 400, resource)
            self.assert_hardened(response)

    def test_consent_page(self):
        response = self.logged_in_client().get(
            "/oauth/authorize/", self.authorize_params(self.client_id, self.challenge)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fiktivní MCP klient")
        self.assertContains(response, "http://127.0.0.1:43123")
        self.assertContains(response, "Číst data v OLAF Events")
        self.assert_hardened(response)

    def test_consent_post_requires_csrf(self):
        browser = self.logged_in_client(enforce_csrf=True)
        params = self.authorize_params(self.client_id, self.challenge)
        response = browser.post("/oauth/authorize/", {**params, "allow": "Authorize", "scope_choice": params["scope"].split()})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Grant.objects.count(), 0)

    def test_consent_with_csrf_token_succeeds(self):
        browser = self.logged_in_client(enforce_csrf=True)
        params = self.authorize_params(self.client_id, self.challenge)
        page = browser.get("/oauth/authorize/", params)
        token = page.context["csrf_token"]
        response = browser.post(
            "/oauth/authorize/", {
                **params,
                "allow": "Authorize",
                "scope_choice": params["scope"].split(),
                "csrfmiddlewaretoken": token,
            }
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("code=", response["Location"])

    def test_deny_returns_access_denied(self):
        params = self.authorize_params(self.client_id, self.challenge)
        response = self.logged_in_client().post("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 302)
        self.assertIn("error=access_denied", response["Location"])

    def test_pkce_is_mandatory_and_s256_only(self):
        self.assertIsNone(
            self.obtain_code(self.client_id, self.challenge, code_challenge="", code_challenge_method="")
        )
        self.assertIsNone(
            self.obtain_code(self.client_id, self.verifier, code_challenge_method="plain")
        )
        self.assertEqual(Grant.objects.count(), 0)

    def test_loopback_port_may_vary(self):
        app_id = self.register_ok(redirect_uris=["http://127.0.0.1/callback"])
        code = self.obtain_code(app_id, self.challenge, redirect_uri="http://127.0.0.1:51515/callback")
        self.assertIsNotNone(code)

    def test_https_port_and_path_must_match(self):
        app_id = self.register_ok(redirect_uris=["https://klient.example.invalid/cb"])
        browser = self.logged_in_client()
        for uri in (
            "https://klient.example.invalid:8443/cb",
            "https://klient.example.invalid/cb2",
            "https://jiny-host.example.invalid/cb",
        ):
            params = self.authorize_params(app_id, self.challenge, redirect_uri=uri)
            response = browser.get("/oauth/authorize/", params)
            self.assertNotEqual(response.status_code, 302, uri)
            response = browser.post("/oauth/authorize/", {**params, "allow": "Authorize", "scope_choice": params["scope"].split()})
            self.assertFalse(
                response.status_code == 302 and response["Location"].startswith(uri), uri
            )
        self.assertEqual(Grant.objects.count(), 0)

    def test_unknown_scope_rejected(self):
        self.assertIsNone(self.obtain_code(self.client_id, self.challenge, scope="admin"))


class TokenTests(McpTestBase):
    def test_full_flow_issues_resource_bound_hashed_tokens(self):
        tokens, _client_id = self.issue_tokens()
        self.assertEqual(tokens["token_type"], "Bearer")
        self.assertEqual(tokens["scope"], "events:read")
        self.assertLessEqual(tokens["expires_in"], 3600)
        access = AccessToken.objects.get(user=self.user)
        self.assertEqual(access.token, "")
        self.assertTrue(access.token_checksum)
        self.assertEqual(access.resource, [RESOURCE])
        refresh = RefreshToken.objects.get(user=self.user)
        self.assertNotEqual(refresh.token, tokens["refresh_token"])

    def test_code_is_single_use(self):
        client_id = self.register_ok()
        verifier, challenge = pkce_pair()
        code = self.obtain_code(client_id, challenge)
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": LOOPBACK_CB,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": RESOURCE,
        }
        self.assertEqual(self.anon.post("/oauth/token/", data).status_code, 200)
        self.assertEqual(self.anon.post("/oauth/token/", data).status_code, 400)

    def test_wrong_verifier_and_expired_code(self):
        client_id = self.register_ok()
        verifier, challenge = pkce_pair()
        code = self.obtain_code(client_id, challenge)
        base = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": LOOPBACK_CB,
            "client_id": client_id,
            "resource": RESOURCE,
        }
        bad = self.anon.post("/oauth/token/", {**base, "code_verifier": pkce_pair()[0]})
        self.assertEqual(bad.status_code, 400)
        code2 = self.obtain_code(client_id, challenge)
        Grant.objects.update(expires=timezone.now() - timedelta(seconds=1))
        expired = self.anon.post(
            "/oauth/token/", {**base, "code": code2, "code_verifier": verifier}
        )
        self.assertEqual(expired.status_code, 400)

    def test_code_bound_to_client(self):
        client_id = self.register_ok()
        other_id = self.register_ok()
        verifier, challenge = pkce_pair()
        code = self.obtain_code(client_id, challenge)
        response = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOOPBACK_CB,
                "client_id": other_id,
                "code_verifier": verifier,
                "resource": RESOURCE,
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_refresh_rotation_and_reuse_revokes_family(self):
        tokens, client_id = self.issue_tokens()
        first = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        self.assertEqual(first.status_code, 200)
        rotated = first.json()
        self.assertNotEqual(rotated["refresh_token"], tokens["refresh_token"])
        self.assertEqual(self.rpc("ping", rotated["access_token"]).status_code, 200)

        reuse = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        self.assertEqual(reuse.status_code, 400)
        # Opakované použití zneplatní i nově vydaný token.
        self.assertEqual(self.rpc("ping", rotated["access_token"]).status_code, 401)

    def test_refresh_bound_to_client(self):
        tokens, _client_id = self.issue_tokens()
        other_id = self.register_ok()
        response = self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": other_id},
        )
        self.assertEqual(response.status_code, 400)

    def test_refresh_keeps_resource_binding(self):
        tokens, client_id = self.issue_tokens()
        self.anon.post(
            "/oauth/token/",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
        for access in AccessToken.objects.filter(user=self.user):
            self.assertEqual(access.resource, [RESOURCE])

    def test_client_credentials_rejected_even_for_admin_created_app(self):
        app = Application(
            name="Admin aplikace",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )
        secret = "fiktivni-tajemstvi-" + secrets.token_urlsafe(16)
        app.client_secret = secret
        app.save()
        response = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "client_credentials",
                "client_id": app.client_id,
                "client_secret": secret,
                "scope": "events:read",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AccessToken.objects.count(), 0)

    def test_revocation(self):
        tokens, client_id = self.issue_tokens()
        response = self.anon.post(
            "/oauth/revoke_token/",
            {"token": tokens["access_token"], "client_id": client_id},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rpc("ping", tokens["access_token"]).status_code, 401)


class McpAuthTests(McpTestBase):
    def test_missing_token_returns_401_with_metadata_pointer(self):
        response = self.rpc("ping", None)
        self.assertEqual(response.status_code, 401)
        header = response["WWW-Authenticate"]
        self.assertTrue(header.startswith("Bearer "))
        self.assertIn(
            'resource_metadata="'
            f'{settings.API_PUBLIC_URL.rstrip("/")}/.well-known/oauth-protected-resource/mcp"',
            header,
        )
        self.assertIn('scope="events:read"', header)
        self.assertNotIn("error=", header)

    def test_invalid_tokens_rejected(self):
        expired = self.raw_token(user=self.user, expires_in=-10)
        no_resource = self.raw_token(user=self.user, resource=[])
        other_resource = self.raw_token(user=self.user, resource=["https://jiny.example.invalid/mcp"])
        no_user = self.raw_token(user=None)
        for label, token in {
            "garbage": "neplatny-token",
            "expired": expired,
            "no resource": no_resource,
            "other resource": other_resource,
            "no user": no_user,
        }.items():
            response = self.rpc("ping", token)
            self.assertEqual(response.status_code, 401, label)
            self.assertIn('error="invalid_token"', response["WWW-Authenticate"], label)

    def test_registration_token_is_not_kept(self):
        # Knihovna při registraci vytvoří registrační token (RFC 7592). Ten
        # klientovi nevydáváme a hned po registraci ho mažeme.
        self.register_ok()
        self.assertFalse(AccessToken.objects.filter(scope="oauth2_provider:registration").exists())
        self.assertFalse(AccessToken.objects.filter(user__isnull=True).exists())

    def test_inactive_user_rejected(self):
        token = self.raw_token(user=self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.rpc("ping", token).status_code, 401)

    def test_session_cookie_alone_is_not_enough(self):
        browser = self.logged_in_client()
        response = browser.post(
            "/mcp",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)

    def test_oauth_token_not_accepted_by_rest_api(self):
        tokens, _ = self.issue_tokens()
        response = self.anon.get(
            "/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {tokens['access_token']}"
        )
        self.assertEqual(response.status_code, 401)

    def test_query_string_token_not_accepted(self):
        token = self.raw_token(user=self.user)
        response = self.anon.post(
            f"/mcp?access_token={token}",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)


class McpProtocolTests(McpTestBase):
    def setUp(self):
        super().setUp()
        self.token = self.raw_token(user=self.user, scope="events:read")

    def test_http_method_rules(self):
        self.assertEqual(self.anon.get("/mcp").status_code, 405)
        self.assertEqual(self.anon.get("/mcp")["Allow"], "POST")
        self.assertEqual(self.anon.delete("/mcp").status_code, 405)

    def test_origin_validation(self):
        response = self.mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            token=self.token,
            HTTP_ORIGIN="https://jiny-host.example.invalid",
        )
        self.assertEqual(response.status_code, 403)
        with self.settings(MCP_ALLOWED_ORIGINS=["https://hub.example.invalid"]):
            response = self.mcp(
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                token=self.token,
                HTTP_ORIGIN="https://hub.example.invalid",
            )
            self.assertEqual(response.status_code, 200)

    def test_content_negotiation(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(
            self.mcp(json.dumps(ping), token=self.token, content_type="text/plain").status_code, 415
        )
        self.assertEqual(
            self.mcp(ping, token=self.token, HTTP_ACCEPT="text/event-stream").status_code, 406
        )
        self.assertEqual(self.mcp(ping, token=self.token, HTTP_ACCEPT="application/json").status_code, 200)

    def test_protocol_version_header(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        bad = self.mcp(ping, token=self.token, HTTP_MCP_PROTOCOL_VERSION="1999-01-01")
        self.assertEqual(bad.status_code, 400)
        for version in ("2025-03-26", "2025-06-18", "2025-11-25"):
            ok = self.mcp(ping, token=self.token, HTTP_MCP_PROTOCOL_VERSION=version)
            self.assertEqual(ok.status_code, 200, version)

    def test_malformed_messages(self):
        parse = self.mcp("{nejson", token=self.token)
        self.assertEqual(parse.status_code, 400)
        self.assertEqual(parse.json()["error"]["code"], -32700)
        batch = self.mcp([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], token=self.token)
        self.assertEqual(batch.status_code, 400)
        self.assertEqual(batch.json()["error"]["code"], -32600)
        wrong_version = self.mcp({"jsonrpc": "1.0", "id": 1, "method": "ping"}, token=self.token)
        self.assertEqual(wrong_version.json()["error"]["code"], -32600)
        bad_id = self.mcp({"jsonrpc": "2.0", "id": {"x": 1}, "method": "ping"}, token=self.token)
        self.assertEqual(bad_id.status_code, 400)
        bad_params = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []}, token=self.token)
        self.assertEqual(bad_params.json()["error"]["code"], -32602)

    def test_notifications_and_responses_get_202(self):
        note = self.mcp({"jsonrpc": "2.0", "method": "notifications/initialized"}, token=self.token)
        self.assertEqual(note.status_code, 202)
        self.assertEqual(note.content, b"")
        reply = self.mcp({"jsonrpc": "2.0", "id": 9, "result": {}}, token=self.token)
        self.assertEqual(reply.status_code, 202)

    def test_initialize(self):
        response = self.rpc(
            "initialize",
            self.token,
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Mcp-Session-Id", response)
        self.assertEqual(response["Cache-Control"], "no-store")
        result = response.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(
            result["capabilities"],
            {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
        )
        self.assertEqual(result["serverInfo"]["name"], "olaf-events")

    def test_initialize_unknown_version_gets_latest(self):
        result = self.rpc("initialize", self.token, {"protocolVersion": "2099-01-01"}).json()
        self.assertEqual(result["result"]["protocolVersion"], "2025-11-25")

    def test_ping(self):
        response = self.rpc("ping", self.token, request_id="abc")
        self.assertEqual(response.json(), {"jsonrpc": "2.0", "id": "abc", "result": {}})

    def test_modern_discover_falls_back(self):
        response = self.rpc("server/discover", self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["error"]["code"], -32601)

    def test_unknown_method(self):
        self.assertEqual(self.rpc("resources/list", self.token).json()["error"]["code"], -32601)

    def test_tools_list_by_scope(self):
        tools = self.rpc("tools/list", self.token).json()["result"]["tools"]
        # Od E1c registr obsahuje i čtecí nástroje Events; všechny jen pro čtení.
        self.assertIn("whoami", [t["name"] for t in tools])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        whoami = next(t for t in tools if t["name"] == "whoami")
        self.assertEqual(whoami["inputSchema"]["type"], "object")
        self.assertTrue(whoami["annotations"]["readOnlyHint"])
        write_only = self.raw_token(user=self.user, scope="events:write")
        # Od E1e vidí zápisový token jen zápisové nástroje, žádný čtecí.
        listed = self.rpc("tools/list", write_only).json()["result"]["tools"]
        self.assertTrue(listed)
        self.assertTrue(all(not t["annotations"]["readOnlyHint"] for t in listed))

    def test_whoami(self):
        response = self.rpc("tools/call", self.token, {"name": "whoami", "arguments": {}})
        result = response.json()["result"]
        self.assertFalse(result["isError"])
        data = result["structuredContent"]
        self.assertEqual(data["name"], "Testovací Uživatel")
        self.assertEqual(data["client"], "DB klient")
        self.assertEqual(data["scopes"], ["events:read"])
        self.assertEqual(json.loads(result["content"][0]["text"]), data)
        self.assertNotIn(self.user.email, response.content.decode())

    def test_whoami_via_real_oauth_flow(self):
        tokens, _ = self.issue_tokens()
        response = self.rpc("tools/call", tokens["access_token"], {"name": "whoami"})
        self.assertEqual(response.json()["result"]["structuredContent"]["client"], "Fiktivní MCP klient")

    def test_tool_call_errors(self):
        write_only = self.raw_token(user=self.user, scope="events:write")
        cases = [
            (self.token, {"name": "neexistuje"}),
            (self.token, {"name": None}),
            (write_only, {"name": "whoami"}),
            (self.token, {"name": "whoami", "arguments": ["x"]}),
        ]
        for token, params in cases:
            body = self.rpc("tools/call", token, params).json()
            self.assertEqual(body["error"]["code"], -32602, params)
        # Chybný vstup existujícího nástroje je chyba provedení (isError),
        # aby se model mohl opravit (MCP 2025-11-25).
        body = self.rpc(
            "tools/call", self.token, {"name": "whoami", "arguments": {"navic": 1}}
        ).json()
        self.assertTrue(body["result"]["isError"])
        self.assertNotIn("structuredContent", body["result"])

    def test_internal_error_does_not_leak(self):
        failing = mcp_tools.Tool(
            name="whoami",
            title="x",
            description="x",
            required_scope=mcp_tools.READ_SCOPE,
            domain="core",
            any_domain_read=True,
            handler=mock.Mock(side_effect=RuntimeError("tajny detail")),
        )
        with mock.patch.dict(mcp_tools.REGISTRY, {"whoami": failing}), self.assertLogs("olaf_mcp", "ERROR"):
            response = self.rpc("tools/call", self.token, {"name": "whoami"})
        body = response.json()
        self.assertEqual(body["error"], {"code": -32603, "message": "Internal error"})
        self.assertNotIn("tajny", response.content.decode())

    def test_writing_tool_must_require_write_scope(self):
        with self.assertRaises(ValueError):
            mcp_tools.Tool(
                name="x",
                title="x",
                description="x",
                required_scope=mcp_tools.READ_SCOPE,
                domain="events",
                handler=lambda ctx, args: {},
                is_writing=True,
            )


class HardeningTests(McpTestBase):
    """Negativní scénáře doplněné po revizi QA a bezpečnosti."""

    def test_approval_prompt_auto_cannot_skip_consent(self):
        _tokens, client_id = self.issue_tokens()
        _verifier, challenge = pkce_pair()
        params = self.authorize_params(client_id, challenge, approval_prompt="auto")
        response = self.logged_in_client().get("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Povolit")
        self.assertEqual(Grant.objects.filter(application__client_id=client_id).count(), 0)

    def test_multiple_resource_parameters_rejected(self):
        client_id = self.register_ok()
        _verifier, challenge = pkce_pair()
        params = self.authorize_params(client_id, challenge)
        params["resource"] = ["https://jiny.example.invalid/mcp", RESOURCE]
        response = self.logged_in_client().get("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 400)

    def test_token_request_for_other_resource_rejected(self):
        client_id = self.register_ok()
        verifier, challenge = pkce_pair()
        code = self.obtain_code(client_id, challenge)
        response = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOOPBACK_CB,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": "https://jiny.example.invalid/mcp",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AccessToken.objects.filter(user=self.user).count(), 0)

    def test_refresh_cannot_escalate_scope_or_change_resource(self):
        tokens, client_id = self.issue_tokens(scope="events:read")
        escalate = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
                "scope": "events:read events:write",
            },
        )
        self.assertEqual(escalate.status_code, 400)
        other = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
                "resource": "https://jiny.example.invalid/mcp",
            },
        )
        self.assertEqual(other.status_code, 400)
        for access in AccessToken.objects.filter(user=self.user):
            self.assertEqual(access.resource, [RESOURCE])
            self.assertEqual(access.scope, "events:read")

    def test_pkce_errors_on_get_show_error_page(self):
        client_id = self.register_ok()
        _verifier, challenge = pkce_pair()
        params = self.authorize_params(
            client_id, challenge, code_challenge="", code_challenge_method=""
        )
        response = self.logged_in_client().get("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Location", response)
        AuthorizationTests.assert_hardened(self, response)
        self.assertEqual(Grant.objects.count(), 0)

    def test_client_name_is_escaped_on_consent_page(self):
        client_id = self.register_ok(client_name="<script>alert(1)</script>")
        _verifier, challenge = pkce_pair()
        response = self.logged_in_client().get(
            "/oauth/authorize/", self.authorize_params(client_id, challenge)
        )
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")

    def test_consent_form_from_page_round_trip(self):
        client_id = self.register_ok()
        verifier, challenge = pkce_pair()
        browser = self.logged_in_client(enforce_csrf=True)
        page = browser.get("/oauth/authorize/", self.authorize_params(client_id, challenge))
        form = page.context["form"]
        data = {name: form[name].value() or "" for name in form.fields if form[name].is_hidden}
        self.assertEqual(data["resource"], RESOURCE)
        data.update(
            {
                "allow": "Authorize",
                "scope_choice": ["events:read"],
                "csrfmiddlewaretoken": page.context["csrf_token"],
            }
        )
        response = browser.post("/oauth/authorize/", data)
        self.assertEqual(response.status_code, 302)
        code = parse_qs(urlsplit(response["Location"]).query)["code"][0]
        token = self.anon.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": LOOPBACK_CB,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": RESOURCE,
            },
        )
        self.assertEqual(token.status_code, 200)

    def test_confidential_client_requires_secret(self):
        response = self.register(
            token_endpoint_auth_method="client_secret_basic",
            redirect_uris=["https://klient.example.invalid/cb"],
        )
        data = response.json()
        app = Application.objects.get(client_id=data["client_id"])
        from django.contrib.auth.hashers import check_password

        self.assertTrue(check_password(data["client_secret"], app.client_secret))
        verifier, challenge = pkce_pair()
        base = {
            "grant_type": "authorization_code",
            "redirect_uri": "https://klient.example.invalid/cb",
            "client_id": data["client_id"],
            "code_verifier": verifier,
            "resource": RESOURCE,
        }
        code = self.obtain_code(
            data["client_id"], challenge, redirect_uri="https://klient.example.invalid/cb"
        )
        self.assertIn(
            self.anon.post("/oauth/token/", {**base, "code": code}).status_code, (400, 401)
        )
        code = self.obtain_code(
            data["client_id"], challenge, redirect_uri="https://klient.example.invalid/cb"
        )
        ok = self.anon.post(
            "/oauth/token/", {**base, "code": code, "client_secret": data["client_secret"]}
        )
        self.assertEqual(ok.status_code, 200)

    def test_api_token_not_accepted_by_mcp(self):
        from accounts.models import APIToken

        api_token = APIToken.objects.create(user=self.user, label="fiktivní")
        response = self.rpc("ping", api_token.key)
        self.assertEqual(response.status_code, 401)

    def test_bad_origin_rejected_before_auth(self):
        response = self.mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTP_ORIGIN="null"
        )
        self.assertEqual(response.status_code, 403)

    def test_body_limits(self):
        token = self.raw_token(user=self.user)
        big = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": "a" * (1024 * 1024)}})
        self.assertEqual(self.mcp(big, token=token).status_code, 413)
        response = self.anon.post(
            "/oauth/register/",
            json.dumps({"redirect_uris": [LOOPBACK_CB], "x": "a" * 20000}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 413)

    @override_settings(MCP_DCR_RATE_PER_HOUR=1)
    def test_invalid_registrations_do_not_consume_limit(self):
        for _ in range(3):
            self.assertEqual(self.register(grant_types=["password"]).status_code, 400)
        self.register_ok()
        self.assertEqual(self.register().status_code, 429)

    def test_read_write_token_lists_whoami(self):
        token = self.raw_token(user=self.user, scope="events:read events:write")
        tools = self.rpc("tools/list", token).json()["result"]["tools"]
        self.assertEqual(
            [t["name"] for t in tools],
            sorted(name for name, tool in mcp_tools.REGISTRY.items()),
        )


class SecurityReviewFixTests(McpTestBase):
    def test_skip_authorization_app_rejected(self):
        app = Application.objects.create(
            name="Admin aplikace",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=LOOPBACK_CB,
            skip_authorization=True,
        )
        _verifier, challenge = pkce_pair()
        response = self.logged_in_client().get(
            "/oauth/authorize/", self.authorize_params(app.client_id, challenge)
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Grant.objects.count(), 0)

    def test_multi_audience_token_rejected_by_mcp(self):
        token = self.raw_token(user=self.user, resource=[RESOURCE, "https://jiny.example.invalid/mcp"])
        self.assertEqual(self.rpc("ping", token).status_code, 401)

    def test_consent_shows_punycode_host(self):
        client_id = self.register_ok(redirect_uris=["https://xn--kln-sla.example.invalid/cb"])
        _verifier, challenge = pkce_pair()
        params = self.authorize_params(
            client_id, challenge, redirect_uri="https://xn--kln-sla.example.invalid/cb"
        )
        response = self.logged_in_client().get("/oauth/authorize/", params)
        self.assertContains(response, "https://xn--kln-sla.example.invalid")
        self.assertContains(response, "neověřuje")

    def test_invalid_port_redirect_uri_rejected(self):
        self.assertFalse(is_allowed_redirect_uri("https://a.example.invalid:99999/cb"))
        self.assertEqual(
            self.register(redirect_uris=["https://a.example.invalid:99999/cb"]).status_code, 400
        )

    def test_oauth_models_not_in_admin(self):
        from django.contrib import admin

        self.assertFalse(admin.site.is_registered(Application))
        self.assertFalse(admin.site.is_registered(AccessToken))
