"""Registrace bez účtu → dokončení účtu hosta (C4).

Fiktivní uživatelé, žádné skutečné e-maily (locmem backend).

Pokrývá:
- výzvu k vytvoření účtu v potvrzovacím e-mailu hosta (bez tokenu),
- odkaz pro dokončení účtu jen do schránky (claim/request, vždy 202),
- dokončení: heslo nastaví jen držitel tokenu, e-mail ověřen, ostatní
  tokeny zneplatněny, jednorázovost,
- členství jen ve vybraných komunitách z potvrzených registrací podle
  pravidel auto-členství (veřejná → aktivní, neveřejná / soukromá →
  žádost), bez duplicit a bez obnovy odebraných záznamů,
- převzetí účtu přes signup už heslo nenastaví,
- běžné ověření e-mailu členství nezakládá (nález D-1 se nezhoršuje).
"""
from __future__ import annotations

from datetime import timedelta

from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from events.emails import send_rsvp_confirmation
from events.models import RSVP, Event
from workspaces.models import Workspace
from workspaces.models import WorkspaceMember as M

from .models import EmailVerificationToken, PasswordResetToken, User

PASSWORD = "lesni-cesta-2026"


def _user(tag: str, *, verified: bool = True) -> User:
    return User.objects.create_user(
        email=f"{tag}@example.test", password="pass-abcdef-1234",
        first_name=tag.capitalize(), last_name="Testová", email_verified=verified,
    )


def _guest(tag: str = "host") -> User:
    """Stejně jako anonymní registrace (create_light_user)."""
    u = User(email=f"{tag}@example.test", first_name="Hana", last_name="Hostová",
             email_verified=False)
    u.set_unusable_password()
    u.save()
    return u


def _ws(slug: str, owner: User, **extra) -> Workspace:
    ws = Workspace.objects.create(slug=slug, name=slug.title(), **extra)
    M.objects.create(workspace=ws, user=owner, role=M.ROLE_OWNER)
    return ws


def _event(ws: Workspace, slug: str) -> Event:
    starts = timezone.now() + timedelta(days=20)
    return Event.objects.create(
        workspace=ws, slug=slug, title=f"Akce {slug}", starts_at=starts,
        ends_at=starts + timedelta(hours=5), status=Event.STATUS_PUBLISHED,
    )


class ClaimBase(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.owner = _user("vlastnik")
        self.pub = _ws("verejna", self.owner, visibility=Workspace.VISIBILITY_PUBLIC)
        self.priv = _ws("soukroma", self.owner, visibility=Workspace.VISIBILITY_PRIVATE)
        self.unl = _ws("neverejna", self.owner, visibility=Workspace.VISIBILITY_UNLISTED)
        self.removed_ws = _ws("odebrana", self.owner, visibility=Workspace.VISIBILITY_PUBLIC)
        self.guest = _guest()
        for ws in (self.pub, self.priv, self.unl, self.removed_ws):
            RSVP.objects.create(event=_event(ws, f"a-{ws.slug}"), user=self.guest,
                                status=RSVP.STATUS_YES)
        # Dřív odebraný člen — záznam se nesmí obnovit.
        M.objects.create(workspace=self.removed_ws, user=self.guest,
                         role=M.ROLE_MEMBER, status=M.STATUS_REMOVED)
        # Neschválená registrace členství nedává.
        self.waiting_ws = _ws("cekajici", self.owner, visibility=Workspace.VISIBILITY_PUBLIC)
        RSVP.objects.create(event=_event(self.waiting_ws, "b"), user=self.guest,
                            status=RSVP.STATUS_PENDING_APPROVAL)
        self.client = APIClient()
        mail.outbox.clear()

    def _token(self, user=None) -> str:
        return EmailVerificationToken.objects.create(user=user or self.guest).token

    def _claim(self, token: str, ids=None, password: str = PASSWORD):
        body = {"token": token, "password": password}
        if ids is not None:
            body["join_workspace_ids"] = ids
        return self.client.post(reverse("accounts:claim"), body, format="json")


class ConfirmationEmailCtaTests(ClaimBase):
    def test_guest_gets_cta_without_token(self) -> None:
        rsvp = RSVP.objects.filter(user=self.guest, event__workspace=self.pub).get()
        send_rsvp_confirmation(rsvp)
        msg = mail.outbox[-1]
        html = msg.alternatives[0][0] if msg.alternatives else ""
        for body in (msg.body, html):
            self.assertIn("/dokoncit-ucet?email=host%40example.test", body)
            self.assertIn("Vytvořit účet", body)
        # Žádný token v potvrzení (e-mail se může přeposlat).
        self.assertFalse(EmailVerificationToken.objects.filter(user=self.guest).exists())

    def test_registered_user_gets_no_cta(self) -> None:
        member = _user("clen")
        rsvp = RSVP.objects.create(event=_event(self.pub, "c"), user=member,
                                   status=RSVP.STATUS_YES)
        send_rsvp_confirmation(rsvp)
        msg = mail.outbox[-1]
        self.assertNotIn("dokoncit-ucet", msg.body)
        self.assertNotIn("Vytvořit účet", msg.body)


class ClaimRequestTests(ClaimBase):
    url = reverse("accounts:claim-request")

    def test_unverified_gets_link(self) -> None:
        r = self.client.post(self.url, {"email": "HOST@example.test"}, format="json")
        self.assertEqual(r.status_code, 202)
        self.assertEqual(len(mail.outbox), 1)
        token = EmailVerificationToken.objects.get(user=self.guest)
        self.assertIn(f"/dokoncit-ucet/{token.token}", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["host@example.test"])

    def test_verified_and_unknown_get_same_answer_and_no_mail(self) -> None:
        for email in ("vlastnik@example.test", "nikdo@example.test"):
            r = self.client.post(self.url, {"email": email}, format="json")
            self.assertEqual(r.status_code, 202)
        self.assertEqual(len(mail.outbox), 0)

    def test_inactive_gets_no_mail(self) -> None:
        self.guest.is_active = False
        self.guest.save(update_fields=["is_active"])
        self.client.post(self.url, {"email": "host@example.test"}, format="json")
        self.assertEqual(len(mail.outbox), 0)


class ClaimPreviewTests(ClaimBase):
    url = reverse("accounts:claim-preview")

    def test_lists_claimable_communities_with_rules(self) -> None:
        r = self.client.post(self.url, {"token": self._token()}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["email"], "host@example.test")
        got = {c["workspace_slug"]: c["status"] for c in r.data["communities"]}
        self.assertEqual(got, {"verejna": "active", "soukroma": "pending",
                               "neverejna": "pending"})

    def test_invalid_or_used_token(self) -> None:
        self.assertEqual(self.client.post(self.url, {"token": "x" * 64}, format="json").status_code, 400)
        t = EmailVerificationToken.objects.create(user=self.guest)
        t.mark_used()
        self.assertEqual(self.client.post(self.url, {"token": t.token}, format="json").status_code, 400)

    def test_expired_token(self) -> None:
        t = EmailVerificationToken.objects.create(user=self.guest)
        EmailVerificationToken.objects.filter(pk=t.pk).update(
            created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.client.post(self.url, {"token": t.token}, format="json").status_code, 400)

    def test_preview_does_not_change_anything(self) -> None:
        self.client.post(self.url, {"token": self._token()}, format="json")
        self.guest.refresh_from_db()
        self.assertFalse(self.guest.email_verified)
        self.assertFalse(self.guest.has_usable_password())
        self.assertEqual(M.objects.filter(user=self.guest).count(), 1)  # jen removed


class ClaimCompleteTests(ClaimBase):
    def test_claim_sets_password_verifies_and_logs_in(self) -> None:
        r = self._claim(self._token(), ids=[])
        self.assertEqual(r.status_code, 200, r.content)
        self.guest.refresh_from_db()
        self.assertTrue(self.guest.email_verified)
        self.assertTrue(self.guest.check_password(PASSWORD))
        self.assertEqual(self.client.get(reverse("accounts:me")).status_code, 200)
        # Bez výběru žádné nové členství.
        self.assertEqual(M.objects.filter(user=self.guest).count(), 1)

    def test_selected_memberships_follow_community_rules(self) -> None:
        ids = [self.pub.pk, self.priv.pk, self.unl.pk]
        r = self._claim(self._token(), ids=ids)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(sorted(r.data["joined_workspace_ids"]), sorted(ids))
        st = dict(M.objects.filter(user=self.guest).values_list("workspace__slug", "status"))
        self.assertEqual(st["verejna"], M.STATUS_ACTIVE)
        self.assertEqual(st["soukroma"], M.STATUS_PENDING)
        self.assertEqual(st["neverejna"], M.STATUS_PENDING)
        roles = set(M.objects.filter(user=self.guest).values_list("role", flat=True))
        self.assertEqual(roles, {M.ROLE_MEMBER})

    def test_only_selected_and_only_claimable(self) -> None:
        stranger_ws = _ws("cizi", _user("jiny"), visibility=Workspace.VISIBILITY_PUBLIC)
        ids = [self.pub.pk, self.removed_ws.pk, self.waiting_ws.pk, stranger_ws.pk, 999999]
        r = self._claim(self._token(), ids=ids)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data["joined_workspace_ids"], [self.pub.pk])
        # Odebraný zůstává odebraný, cizí / čekající komunita nic.
        self.assertEqual(M.objects.get(workspace=self.removed_ws, user=self.guest).status,
                         M.STATUS_REMOVED)
        self.assertFalse(M.objects.filter(user=self.guest, workspace__in=[
            self.waiting_ws, stranger_ws, self.priv, self.unl]).exists())

    def test_no_duplicates(self) -> None:
        RSVP.objects.create(event=_event(self.pub, "druha"), user=self.guest,
                            status=RSVP.STATUS_YES)
        self._claim(self._token(), ids=[self.pub.pk, self.pub.pk])
        self.assertEqual(M.objects.filter(user=self.guest, workspace=self.pub).count(), 1)

    def test_token_single_use_and_other_tokens_invalidated(self) -> None:
        t1, t2 = self._token(), self._token()
        reset = PasswordResetToken.objects.create(user=self.guest)
        self.assertEqual(self._claim(t1, ids=[]).status_code, 200)
        self.client.logout()
        self.assertEqual(self._claim(t1, ids=[]).status_code, 400)
        self.assertEqual(self._claim(t2, ids=[], password="jine-heslo-2026").status_code, 400)
        reset.refresh_from_db()
        self.assertIsNotNone(reset.used_at)
        self.guest.refresh_from_db()
        self.assertTrue(self.guest.check_password(PASSWORD))

    def test_verified_account_cannot_be_claimed(self) -> None:
        token = self._token(self.owner)
        r = self._claim(token, ids=[])
        self.assertEqual(r.status_code, 400)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.check_password(PASSWORD))

    def test_weak_password_changes_nothing(self) -> None:
        token = self._token()
        r = self._claim(token, ids=[self.pub.pk], password="123")
        self.assertEqual(r.status_code, 400)
        self.guest.refresh_from_db()
        self.assertFalse(self.guest.email_verified)
        self.assertFalse(M.objects.filter(user=self.guest, workspace=self.pub).exists())
        self.assertIsNone(EmailVerificationToken.objects.get(token=token).used_at)

    def test_pending_rsvp_joins_after_approval_via_existing_rules(self) -> None:
        self._claim(self._token(), ids=[])
        rsvp = RSVP.objects.get(user=self.guest, event__workspace=self.waiting_ws)
        rsvp.status = RSVP.STATUS_YES
        rsvp.save()
        self.assertEqual(M.objects.get(workspace=self.waiting_ws, user=self.guest).status,
                         M.STATUS_ACTIVE)


class TakeoverProtectionTests(ClaimBase):
    def test_signup_with_foreign_email_does_not_set_password(self) -> None:
        attacker_pw = "utocnikovo-heslo-2026"
        r = self.client.post(reverse("accounts:signup"), {
            "email": "host@example.test", "password": attacker_pw,
            "first_name": "Cizí", "last_name": "Osoba",
        }, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["code"], "takeover")
        self.guest.refresh_from_db()
        self.assertFalse(self.guest.has_usable_password())
        self.assertEqual(self.guest.first_name, "Hana")
        # Odkaz jde jen do schránky hosta, ne v odpovědi.
        self.assertNotIn("token", r.data)
        self.assertEqual(mail.outbox[-1].to, ["host@example.test"])
        # Útočník se nepřihlásí ani před, ani po dokončení účtu vlastníkem.
        login = reverse("accounts:login")
        creds = {"email": "host@example.test", "password": attacker_pw}
        self.assertNotEqual(self.client.post(login, creds, format="json").status_code, 200)
        token = EmailVerificationToken.objects.filter(user=self.guest).latest("created_at").token
        self.assertEqual(self._claim(token, ids=[]).status_code, 200)
        other = APIClient()
        self.assertNotEqual(other.post(login, creds, format="json").status_code, 200)
        self.assertEqual(other.post(login, {"email": "host@example.test", "password": PASSWORD},
                                    format="json").status_code, 200)

    def test_plain_verify_creates_no_memberships(self) -> None:
        # Host s heslem (např. starší převzatý účet) — prosté ověření
        # e-mailu členství nezakládá (D-1 se nezhoršuje).
        self.guest.set_password(PASSWORD)
        self.guest.save()
        r = self.client.post(reverse("accounts:verify"), {"token": self._token()}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(list(M.objects.filter(user=self.guest).values_list("status", flat=True)),
                         [M.STATUS_REMOVED])

    def test_plain_verify_refuses_guest_without_password(self) -> None:
        # Token z e-mailu pro dokončení účtu vložený do /verify nesmí
        # udělat ověřený účet bez hesla; token zůstane použitelný.
        token = self._token()
        r = self.client.post(reverse("accounts:verify"), {"token": token}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "claim_required")
        self.guest.refresh_from_db()
        self.assertFalse(self.guest.email_verified)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self._claim(token, ids=[]).status_code, 200)
        self.guest.refresh_from_db()
        self.assertTrue(self.guest.email_verified)
        self.assertTrue(self.guest.has_usable_password())

    def test_old_verify_link_after_claim_reports_already_verified(self) -> None:
        # Starší odkaz z e-mailu otevřený po dokončení účtu nemá hlásit
        # chybu, ale ani nesmí přihlásit.
        old = self._token()
        claim_token = self._token()
        self.assertEqual(self._claim(claim_token, ids=[]).status_code, 200)
        other = APIClient()
        r = other.post(reverse("accounts:verify"), {"token": old}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["code"], "already_verified")
        self.assertNotIn("_auth_user_id", other.session)


class ResendForGuestTests(ClaimBase):
    def test_resend_for_guest_sends_claim_link(self) -> None:
        r = self.client.post(reverse("accounts:verify-resend"),
                             {"email": "host@example.test"}, format="json")
        self.assertEqual(r.status_code, 202)
        self.assertIn("/dokoncit-ucet/", mail.outbox[-1].body)

    def test_resend_for_user_with_password_sends_verification(self) -> None:
        _user("bezoovereni", verified=False)
        self.client.post(reverse("accounts:verify-resend"),
                         {"email": "bezoovereni@example.test"}, format="json")
        self.assertIn("/verify-email/", mail.outbox[-1].body)
