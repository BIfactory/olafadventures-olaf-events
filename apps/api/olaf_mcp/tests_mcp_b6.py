"""Produkční konfigurace MCP a OAuth za proxy (HTTPS, HSTS, Origin, proxy).

Jen fiktivní adresy (example.invalid). Spoofování X-Forwarded-For a kontrola
Origin na /mcp jsou pokryty v tests_mcp_e1a a tests_mcp_e1b.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import Client, SimpleTestCase, TestCase, override_settings

from olaf_mcp import deploy_checks

API_DIR = Path(__file__).resolve().parents[1]
GOOD = {
    "MCP_ENABLED": True,
    "DEBUG": False,
    "API_PUBLIC_URL": "https://api.example.invalid",
    "MCP_ALLOWED_ORIGINS": [],
    "MCP_TRUSTED_PROXY_HOPS": 1,
}


def conf(**overrides):
    return SimpleNamespace(**{**GOOD, **overrides})


class ProductionConfigTests(SimpleTestCase):
    def test_valid_configuration(self):
        self.assertEqual(deploy_checks.production_errors(conf()), [])
        for url in ("https://api.example.invalid/", "https://api.example.invalid:8443"):
            self.assertEqual(deploy_checks.production_errors(conf(API_PUBLIC_URL=url)), [])
        ok = ["https://hub.example.invalid", "https://xn--hub-zxa.example.invalid:8443"]
        self.assertEqual(deploy_checks.production_errors(conf(MCP_ALLOWED_ORIGINS=ok)), [])
        for hops in (0, 5):
            self.assertEqual(deploy_checks.production_errors(conf(MCP_TRUSTED_PROXY_HOPS=hops)), [])

    def test_public_url_must_be_plain_https(self):
        for url in (
            "http://localhost:8000",
            "http://api.example.invalid",
            "https://",
            "",
            "https://api.example.invalid/api",
            "https://api.example.invalid?x=1",
            "https://api.example.invalid#x",
            "https://u:p@api.example.invalid",
            "https://api.example.invalid:99999",
            "ftp://api.example.invalid",
            "https://api.example.invalid\n",
            "https://a b.example.invalid",
            "HTTPS://api.example.invalid",
            "https://API.example.invalid",
            "https://api.example.invalid:0",
        ):
            with self.subTest(url=url):
                self.assertEqual(len(deploy_checks.production_errors(conf(API_PUBLIC_URL=url))), 1)

    def test_allowed_origins_must_be_exact(self):
        for origin in (
            "https://Hub.example.invalid",
            "https://hub.example.invalid/",
            "http://hub.example.invalid",
            "*",
            "null",
            "https://hub.example.invalid/cesta",
            "hub.example.invalid",
            " https://a.b",
            "https://hub.example.invalid\n",
            "https://hub.example.invalid:0",
            "https://hub.example.invalid:99999",
            "https://hub..example.invalid",
            "",
        ):
            with self.subTest(origin=origin):
                errors = deploy_checks.production_errors(conf(MCP_ALLOWED_ORIGINS=[origin]))
                self.assertEqual(len(errors), 1)

    def test_proxy_hops_range(self):
        for hops in (-1, 6, "1", True, None):
            with self.subTest(hops=hops):
                self.assertEqual(
                    len(deploy_checks.production_errors(conf(MCP_TRUSTED_PROXY_HOPS=hops))), 1
                )

    def test_verify_only_for_enabled_server_outside_debug(self):
        bad = {"API_PUBLIC_URL": "http://localhost:8000"}
        deploy_checks.verify(conf(MCP_ENABLED=False, **bad))
        deploy_checks.verify(conf(DEBUG=True, **bad))
        with self.assertRaises(ImproperlyConfigured):
            deploy_checks.verify(conf(**bad))

    def test_proxy_hops_warning(self):
        proxy = ("HTTP_X_FORWARDED_PROTO", "https")
        with override_settings(
            MCP_ENABLED=True, DEBUG=False, SECURE_PROXY_SSL_HEADER=proxy, MCP_TRUSTED_PROXY_HOPS=0
        ):
            self.assertEqual([w.id for w in deploy_checks.proxy_hops_warning()], ["olaf_mcp.W001"])
        with override_settings(
            MCP_ENABLED=True, DEBUG=False, SECURE_PROXY_SSL_HEADER=proxy, MCP_TRUSTED_PROXY_HOPS=1
        ):
            self.assertEqual(deploy_checks.proxy_hops_warning(), [])
        with override_settings(
            MCP_ENABLED=True, DEBUG=False, SECURE_PROXY_SSL_HEADER=None, MCP_TRUSTED_PROXY_HOPS=0
        ):
            self.assertEqual(deploy_checks.proxy_hops_warning(), [])
        with override_settings(
            MCP_ENABLED=False, DEBUG=False, SECURE_PROXY_SSL_HEADER=proxy, MCP_TRUSTED_PROXY_HOPS=0
        ):
            self.assertEqual(deploy_checks.proxy_hops_warning(), [])


@override_settings(MCP_ENABLED=True, ALLOWED_HOSTS=["api.example.invalid", "jiny.example.invalid"])
class ProxyHttpsTests(TestCase):
    """Adresy OAuth se berou jen z API_PUBLIC_URL (vydavatel), nikdy z hlaviček požadavku."""

    def endpoints(self, **extra):
        extra.setdefault("HTTP_HOST", "api.example.invalid")
        data = Client().get("/.well-known/oauth-authorization-server", **extra).json()
        return [data["issuer"]] + [
            data[k] for k in ("authorization_endpoint", "token_endpoint", "registration_endpoint")
        ]

    def test_https_public_url_gives_https_endpoints_behind_proxy(self):
        oauth = {**settings.OAUTH2_PROVIDER, "OIDC_ISS_ENDPOINT": "https://api.example.invalid"}
        with self.settings(
            OAUTH2_PROVIDER=oauth, SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")
        ):
            for extra in (
                {"HTTP_X_FORWARDED_PROTO": "https"},
                {"HTTP_X_FORWARDED_PROTO": "http"},
                {"HTTP_HOST": "jiny.example.invalid", "HTTP_X_FORWARDED_PROTO": "https"},
            ):
                with self.subTest(extra=extra):
                    for url in self.endpoints(**extra):
                        self.assertTrue(url.startswith("https://api.example.invalid"), url)

    def test_spoofed_headers_do_not_change_oauth_urls(self):
        base = settings.API_PUBLIC_URL.rstrip("/")
        for proxy in (None, ("HTTP_X_FORWARDED_PROTO", "https")):
            with self.settings(SECURE_PROXY_SSL_HEADER=proxy):
                for extra in (
                    {
                        "HTTP_X_FORWARDED_PROTO": "https",
                        "HTTP_X_FORWARDED_HOST": "jiny-host.example.invalid",
                    },
                    {"HTTP_HOST": "jiny.example.invalid"},
                ):
                    with self.subTest(proxy=proxy, extra=extra):
                        for url in self.endpoints(**extra):
                            self.assertTrue(url.startswith(base), url)

    def test_ssl_redirect_and_hsts_behind_proxy(self):
        prod = {
            "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https"),
            "SECURE_SSL_REDIRECT": True,
            "SECURE_HSTS_SECONDS": 3600,
        }
        with self.settings(**prod):
            plain = Client().get(
                "/.well-known/oauth-authorization-server",
                HTTP_HOST="api.example.invalid",
                HTTP_X_FORWARDED_PROTO="http",
            )
            self.assertEqual(plain.status_code, 301)
            self.assertTrue(plain["Location"].startswith("https://api.example.invalid/"))
            secure = Client().get(
                "/.well-known/oauth-authorization-server",
                HTTP_HOST="api.example.invalid",
                HTTP_X_FORWARDED_PROTO="https",
            )
            self.assertEqual(secure.status_code, 200)
            self.assertIn("max-age=3600", secure["Strict-Transport-Security"])

    def test_foreign_host_rejected(self):
        response = Client().get(
            "/.well-known/oauth-authorization-server", HTTP_HOST="jiny-host.example.invalid"
        )
        self.assertEqual(response.status_code, 400)


class ProductionSettingsStartupTests(SimpleTestCase):
    """settings_prod v samostatném procesu: HSTS z prostředí a zastavení startu při chybné konfiguraci MCP."""

    def run_prod(self, code, **env):
        base = {
            k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "DJANGO_SECURE_HSTS"))
        }
        base.update(
            {
                "DJANGO_SETTINGS_MODULE": "olaf.settings_prod",
                "DJANGO_SECRET_KEY": "jen-test-b6",
                "API_PUBLIC_URL": "https://api.example.invalid",
            },
            **env,
        )
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=API_DIR,
            env=base,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_hsts_from_environment(self):
        show = "from django.conf import settings as s; import django; django.setup(); print(s.SECURE_HSTS_SECONDS)"
        self.assertEqual(
            self.run_prod(show).stdout.strip(), str(60 * 60 * 24 * 30), "výchozí hodnota beze změny"
        )
        self.assertEqual(
            self.run_prod(show, DJANGO_SECURE_HSTS_SECONDS="31536000").stdout.strip(), "31536000"
        )
        self.assertNotEqual(self.run_prod(show, DJANGO_SECURE_HSTS_SECONDS="-1").returncode, 0)

    def test_enabled_mcp_requires_valid_production_config(self):
        setup = "import django; django.setup(); print('ok')"
        ok = self.run_prod(
            setup, MCP_ENABLED="true", MCP_DOMAINS="events", MCP_TRUSTED_PROXY_HOPS="1"
        )
        self.assertEqual(ok.stdout.strip(), "ok", ok.stderr[-500:])
        for env in (
            {"API_PUBLIC_URL": "http://localhost:8000"},
            {"MCP_ALLOWED_ORIGINS": "https://hub.example.invalid/"},
            {"MCP_TRUSTED_PROXY_HOPS": "9"},
        ):
            with self.subTest(env=env):
                bad = self.run_prod(setup, MCP_ENABLED="true", MCP_DOMAINS="events", **env)
                self.assertNotEqual(bad.returncode, 0)
                self.assertIn("ImproperlyConfigured", bad.stderr)
        off = self.run_prod(setup, MCP_ENABLED="false", API_PUBLIC_URL="http://localhost:8000")
        self.assertEqual(off.stdout.strip(), "ok", "vypnutý MCP: stávající aplikace beze změny")
