"""Ověření e-mailu: opakované otevření odkazu, prošlý a neznámý token,
souběžné požadavky."""

import threading
from datetime import timedelta

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from .models import EmailVerificationToken, User


def _user(email: str = "testa@example.com") -> User:
    return User.objects.create_user(
        email=email,
        password="alpine-hike-2026",
        first_name="Testa",
        last_name="Fiktivní",
    )


class VerifyEmailRepeatTests(TestCase):
    def setUp(self) -> None:
        self.user = _user()
        self.token = EmailVerificationToken.objects.create(user=self.user)
        self.url = reverse("accounts:verify")
        self.me_url = reverse("accounts:me")

    def _post(self, client: APIClient, token: str):
        return client.post(self.url, {"token": token}, format="json")

    def test_second_open_reports_already_verified_without_login(self) -> None:
        first = APIClient()
        self.assertEqual(self._post(first, self.token.token).status_code, 200)
        self.assertEqual(first.get(self.me_url).status_code, 200)

        # Druhé otevření v jiném prohlížeči (skener, jiná aplikace).
        second = APIClient()
        resp = self._post(second, self.token.token)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["code"], "already_verified")
        self.assertNotIn("email", resp.json())
        self.assertIn(second.get(self.me_url).status_code, (401, 403))

    def test_unused_token_of_verified_user_is_spent_without_login(self) -> None:
        other = EmailVerificationToken.objects.create(user=self.user)
        self.assertEqual(self._post(APIClient(), self.token.token).status_code, 200)

        client = APIClient()
        resp = self._post(client, other.token)
        self.assertEqual(resp.json()["code"], "already_verified")
        self.assertIn(client.get(self.me_url).status_code, (401, 403))
        other.refresh_from_db()
        self.assertIsNotNone(other.used_at)

    def test_unknown_token_is_invalid(self) -> None:
        resp = self._post(APIClient(), "neexistujici-token")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.json()["code"], "invalid")

    def test_expired_token_is_expired_and_does_not_verify(self) -> None:
        EmailVerificationToken.objects.filter(pk=self.token.pk).update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        client = APIClient()
        resp = self._post(client, self.token.token)
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.json()["code"], "expired")
        self.user.refresh_from_db()
        self.assertFalse(self.user.email_verified)
        self.assertIn(client.get(self.me_url).status_code, (401, 403))

    def test_used_token_of_unverified_user_stays_rejected(self) -> None:
        self.token.mark_used()
        resp = self._post(APIClient(), self.token.token)
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.json()["code"], "invalid")
        self.user.refresh_from_db()
        self.assertFalse(self.user.email_verified)


class VerifyEmailConcurrencyTests(TransactionTestCase):
    def test_parallel_requests_log_in_once(self) -> None:
        user = _user("soubeh@example.com")
        token = EmailVerificationToken.objects.create(user=user)
        url = reverse("accounts:verify")
        results: list[dict] = []
        barrier = threading.Barrier(2)

        def run() -> None:
            try:
                barrier.wait()
                resp = APIClient().post(url, {"token": token.token}, format="json")
                results.append({"status": resp.status_code, **resp.json()})
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sorted(r["status"] for r in results), [200, 200])
        logged_in = [r for r in results if "email" in r]
        already = [r for r in results if r.get("code") == "already_verified"]
        self.assertEqual(len(logged_in), 1)
        self.assertEqual(len(already), 1)
