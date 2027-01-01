"""Formuláře MCP (souhlas, potvrzení změny, odvolání) a původ požadavku.

Stránky musí prohlížeči dovolit poslat vlastní původ; neznámý ("null")
a cizí původ se dál odmítá. Jen fiktivní uživatelé a data.
"""
from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from django.test import Client, override_settings
from django.urls import reverse
from oauth2_provider.models import AccessToken, Grant

from olaf_mcp.models import McpConfirmation
from olaf_mcp.tests_mcp_e1a import pkce_pair
from olaf_mcp.tests_mcp_e1e import WRITE, WriteBase

OWN = "https://testserver"
REJECTED = ("null", "https://example.invalid")


@override_settings(CSRF_TRUSTED_ORIGINS=[])
class FormOriginTests(WriteBase):
    auto_approve = False

    def setUp(self):
        super().setUp()
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.owner)

    def check_form(self, page_url, post_url, data, success, unchanged, changed):
        page = self.browser.get(page_url, secure=True)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "same-origin")
        data = {**data, "csrfmiddlewaretoken": str(page.context["csrf_token"])}
        for origin in REJECTED:
            with self.subTest(origin=origin):
                response = self.browser.post(post_url, data, secure=True, HTTP_ORIGIN=origin)
                self.assertEqual(response.status_code, 403)
                self.assertTrue(unchanged())
        without_token = {k: v for k, v in data.items() if k != "csrfmiddlewaretoken"}
        response = self.browser.post(post_url, without_token, secure=True, HTTP_ORIGIN=OWN)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(unchanged())
        response = self.browser.post(post_url, data, secure=True, HTTP_ORIGIN=OWN)
        self.assertEqual(response.status_code, success)
        self.assertTrue(changed())

    def test_consent(self):
        params = self.authorize_params(self.register_ok(), pkce_pair()[1])
        url = "/oauth/authorize/"
        self.check_form(
            f"{url}?{urlencode(params)}", url,
            {**params, "allow": "Authorize", "scope_choice": params["scope"].split()}, 302,
            lambda: not Grant.objects.exists(), lambda: Grant.objects.count() == 1,
        )

    def test_confirmation(self):
        preview = self.wok(
            self.owner, "update_event", {"event_id": self.event.public_id, "title": "Nový název"}
        )
        path = urlsplit(preview["approval_url"]).path
        self.check_form(
            path, path, {"decision": "approve"}, 200,
            lambda: McpConfirmation.objects.get().approved_at is None,
            lambda: McpConfirmation.objects.get().approved_at is not None,
        )

    def test_revoke(self):
        self.token_for(self.owner, WRITE)
        token = AccessToken.objects.get(user=self.owner)
        self.check_form(
            reverse("olaf_mcp:connections"),
            reverse("olaf_mcp:revoke", args=[token.application_id]), {}, 302,
            lambda: AccessToken.objects.filter(pk=token.pk).exists(),
            lambda: not AccessToken.objects.filter(pk=token.pk).exists(),
        )
