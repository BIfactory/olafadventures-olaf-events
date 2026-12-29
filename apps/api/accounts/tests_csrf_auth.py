"""CSRF u anonymních endpointů účtů: bez tokenu odmítnuto, s tokenem
z /api/auth/csrf/ projde."""

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from .models import EmailVerificationToken, User

PASSWORD = "alpine-hike-2026"

ANON_ENDPOINTS = [
    "accounts:signup",
    "accounts:verify",
    "accounts:verify-resend",
    "accounts:login",
    "accounts:password-reset-request",
    "accounts:password-reset-confirm",
]


class CsrfAnonymousAuthTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.user = User.objects.create_user(
            email="testa@example.com",
            password=PASSWORD,
            first_name="Testa",
            last_name="Fiktivní",
        )
        self.user.email_verified = True
        self.user.save(update_fields=["email_verified"])

    def _client_with_token(self) -> APIClient:
        client = APIClient(enforce_csrf_checks=True)
        client.get(reverse("accounts:csrf"))
        client.credentials(HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value)
        return client

    def test_every_anonymous_endpoint_rejects_missing_token(self) -> None:
        for name in ANON_ENDPOINTS:
            with self.subTest(endpoint=name):
                client = APIClient(enforce_csrf_checks=True)
                resp = client.post(reverse(name), {}, format="json")
                self.assertEqual(resp.status_code, 403)
                self.assertIn("CSRF", resp.json()["detail"])

    def test_form_login_without_token_is_rejected(self) -> None:
        # Formulářový požadavek bez tokenu.
        client = APIClient(enforce_csrf_checks=True)
        resp = client.post(
            reverse("accounts:login"),
            {"email": "testa@example.com", "password": PASSWORD},
            HTTP_ORIGIN="https://jiny-web.example.invalid",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("_auth_user_id", client.session)

    def test_verify_without_token_does_not_log_in(self) -> None:
        other = User.objects.create_user(
            email="cizi@example.com", password=PASSWORD,
            first_name="Cizí", last_name="Účet",
        )
        token = EmailVerificationToken.objects.create(user=other)
        client = APIClient(enforce_csrf_checks=True)
        resp = client.post(reverse("accounts:verify"), {"token": token.token})
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("_auth_user_id", client.session)
        other.refresh_from_db()
        self.assertFalse(other.email_verified)

    def test_login_with_token_succeeds(self) -> None:
        client = self._client_with_token()
        resp = client.post(
            reverse("accounts:login"),
            {"email": "testa@example.com", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)

    def test_verify_with_token_succeeds(self) -> None:
        other = User.objects.create_user(
            email="nova@example.com", password=PASSWORD,
            first_name="Nová", last_name="Fiktivní",
        )
        token = EmailVerificationToken.objects.create(user=other)
        client = self._client_with_token()
        resp = client.post(reverse("accounts:verify"), {"token": token.token}, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_signup_with_token_succeeds(self) -> None:
        client = self._client_with_token()
        resp = client.post(
            reverse("accounts:signup"),
            {"email": "registrace@example.com", "password": PASSWORD,
             "first_name": "Reg", "last_name": "Fiktivní"},
            format="json",
        )
        self.assertIn(resp.status_code, (200, 201))

    def test_authenticated_endpoints_unchanged(self) -> None:
        # Kontrola u přihlášených zůstává na SessionAuthentication.
        client = self._client_with_token()
        client.post(
            reverse("accounts:login"),
            {"email": "testa@example.com", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(client.get(reverse("accounts:me")).status_code, 200)
