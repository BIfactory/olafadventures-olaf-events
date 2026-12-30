"""Etapa MCP-E1a, B8: návrat na souhlasovou stránku po přihlášení.

Jen fiktivní uživatelé, klienti a adresy.
"""
from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlsplit

from django.test import override_settings
from oauth2_provider.models import Grant

from olaf_mcp.tests_mcp_e1a import McpTestBase, pkce_pair

API_BASE = "https://api.example.invalid"
FRONTEND_BASE = "https://app.example.invalid"


@override_settings(
    API_PUBLIC_URL=f"{API_BASE}/",
    FRONTEND_URL=f"{FRONTEND_BASE}/",
    ALLOWED_HOSTS=["testserver", "jiny.example.invalid"],
)
class LoginReturnTests(McpTestBase):
    def setUp(self):
        super().setUp()
        self.client_id = self.register_ok()
        _verifier, self.challenge = pkce_pair()

    def login_href(self, response) -> str:
        hrefs = re.findall(r'href="([^"]*)"', response.content.decode())
        matches = [h for h in hrefs if h.startswith(f"{FRONTEND_BASE}/login")]
        self.assertEqual(len(matches), 1, hrefs)
        return matches[0]

    def next_url(self, response):
        query = parse_qs(urlsplit(html.unescape(self.login_href(response))).query)
        self.assertEqual(list(query), ["next"])
        self.assertEqual(len(query["next"]), 1)
        return urlsplit(query["next"][0])

    def assert_next(self, response, params):
        target = self.next_url(response)
        self.assertEqual(f"{target.scheme}://{target.netloc}", API_BASE)
        self.assertEqual(target.path, "/oauth/authorize/")
        self.assertEqual(parse_qs(target.query), {key: [value] for key, value in params.items()})

    def test_login_link_carries_authorize_url(self):
        params = self.authorize_params(
            self.client_id, self.challenge, state='a&b=c "<x>" #y'
        )
        response = self.anon.get("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 200)
        self.assert_next(response, params)
        # Do atributu se nedostane nic neošetřeného.
        href = self.login_href(response)
        for char in ("&", "<", ">", "'", " "):
            self.assertNotIn(char, href)
        self.assertNotContains(response, "<x>")
        self.assertEqual(Grant.objects.count(), 0)

    @override_settings(USE_X_FORWARDED_HOST=True)
    def test_request_headers_do_not_change_return_address(self):
        params = self.authorize_params(self.client_id, self.challenge)
        for headers in (
            {"HTTP_HOST": "jiny.example.invalid"},
            {"HTTP_X_FORWARDED_HOST": "jiny.example.invalid", "HTTP_X_FORWARDED_PROTO": "http"},
        ):
            response = self.anon.get("/oauth/authorize/", params, **headers)
            self.assertEqual(response.status_code, 200, headers)
            self.assert_next(response, params)
            self.assertNotContains(response, "jiny.example.invalid")

    def test_logged_in_user_gets_consent_page(self):
        response = self.logged_in_client().get(
            "/oauth/authorize/", self.authorize_params(self.client_id, self.challenge)
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fiktivní MCP klient")
        self.assertContains(response, "Povolit")
        self.assertNotContains(response, f"{FRONTEND_BASE}/login")

    def test_invalid_request_has_no_login_link(self):
        params = self.authorize_params(
            self.client_id, self.challenge, resource="https://jiny.example.invalid/mcp"
        )
        response = self.anon.get("/oauth/authorize/", params)
        self.assertEqual(response.status_code, 400)
        self.assertNotContains(response, f"{FRONTEND_BASE}/login", status_code=400)


class AuthorizeErrorPageTests(McpTestBase):
    """Chyby požadavku na souhlas: stránka na serveru, po POST odpověď klientovi."""

    callback = "https://klient.example.invalid/cb"

    def setUp(self):
        super().setUp()
        self.client_id = self.register_ok(redirect_uris=[self.callback])
        _verifier, self.challenge = pkce_pair()

    def params(self, **overrides) -> dict:
        return self.authorize_params(
            self.client_id, self.challenge, redirect_uri=self.callback, **overrides
        )

    def invalid_variants(self) -> dict:
        without_challenge = self.params()
        del without_challenge["code_challenge"]
        return {
            "unknown scope": self.params(scope="neexistujici"),
            "missing challenge": without_challenge,
            "token response type": self.params(response_type="token"),
            "empty response type": self.params(response_type=""),
        }

    def assert_error_page(self, response, label):
        self.assertEqual(response.status_code, 400, label)
        self.assertNotIn("Location", response, label)
        self.assertEqual(response["Content-Security-Policy"], "frame-ancestors 'none'", label)
        self.assertEqual(response["X-Frame-Options"], "DENY", label)
        self.assertEqual(response["Cache-Control"], "no-store", label)
        self.assertEqual(Grant.objects.count(), 0, label)

    def test_invalid_get_shows_error_page(self):
        browser = self.logged_in_client()
        for label, params in self.invalid_variants().items():
            response = browser.get("/oauth/authorize/", params)
            self.assert_error_page(response, label)
            for value in (self.callback, params["state"], "neexistujici"):
                self.assertNotContains(response, value, status_code=400)

    def test_invalid_head_shows_error_page(self):
        response = self.logged_in_client().head(
            "/oauth/authorize/", self.params(scope="neexistujici")
        )
        self.assert_error_page(response, "head")

    def test_unregistered_client_data_shows_error_page(self):
        browser = self.logged_in_client()
        other_callback = "https://jiny.example.invalid/cb"
        unknown_client = self.params()
        unknown_client["client_id"] = "neznamy-klient"
        cases = {
            "unregistered redirect uri": self.authorize_params(
                self.client_id, self.challenge, redirect_uri=other_callback
            ),
            "unknown client": unknown_client,
        }
        for label, params in cases.items():
            response = browser.get("/oauth/authorize/", params)
            self.assert_error_page(response, label)
            for value in (params["redirect_uri"], params["state"]):
                self.assertNotContains(response, value, status_code=400)

    def test_invalid_get_after_login_shows_error_page(self):
        params = self.params(scope="neexistujici")
        prompt = self.anon.get("/oauth/authorize/", params)
        self.assertEqual(prompt.status_code, 200)
        self.assertContains(prompt, "Nejdřív se přihlaste")
        response = self.logged_in_client().get("/oauth/authorize/", params)
        self.assert_error_page(response, "after login")

    def test_deny_post_redirects_to_client(self):
        response = self.logged_in_client().post("/oauth/authorize/", self.params())
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response["Location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", self.callback)
        query = parse_qs(target.query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertEqual(query["state"], ["stav-123"])
        self.assertEqual(Grant.objects.count(), 0)

    def test_valid_get_shows_consent_page(self):
        response = self.logged_in_client().get("/oauth/authorize/", self.params())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Povolit")
