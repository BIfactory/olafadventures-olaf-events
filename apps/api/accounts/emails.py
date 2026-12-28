from django.conf import settings

from notifications.email_sender import send_branded_email

from .models import EmailVerificationToken, PasswordResetToken, User


def _frontend_url(path: str) -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
    return f"{base}{path}"


def send_verification_email(user: User, token: EmailVerificationToken) -> None:
    send_branded_email(
        subject="Potvrď svůj olaf účet",
        template_base="emails/verify_email",
        context={
            "user": user,
            "link": _frontend_url(f"/verify-email/{token.token}"),
            "expires_hours": 24,
        },
        recipient_list=[user.email],
    )


def send_claim_account_email(user: User, token: EmailVerificationToken) -> None:
    """Dokončení účtu hosta (anonymní registrace na akci). Odkaz s
    jednorázovým tokenem jde jen do schránky — heslo si nastaví až
    vlastník e-mailu na stránce, kam odkaz vede."""
    send_branded_email(
        subject="Dokonči svůj účet na olaf",
        template_base="emails/claim_account",
        context={
            "user": user,
            "link": _frontend_url(f"/dokoncit-ucet/{token.token}"),
            "expires_hours": 24,
        },
        recipient_list=[user.email],
    )


def guest_claim_start_url(email: str) -> str:
    """Odkaz do potvrzovacího e-mailu hosta: stránka, kde si nechá
    poslat odkaz pro dokončení účtu. Bez tokenu — bezpečné i při
    přeposlání e-mailu."""
    from urllib.parse import urlencode

    return _frontend_url(f"/dokoncit-ucet?{urlencode({'email': email})}")


def send_finish_signup_email(user: User) -> None:
    """Nudge pro anon-RSVP usera co nikdy nedokončil signup. User má
    registraci na akci ale ještě si nevytvořil účet — link ho hodí na
    /signup s pre-fillovaným e-mailem. Bez tokenu, bez password reset
    flow. User request 2026-09-11 — 2. vlna „stuck users"."""
    signup_link = _frontend_url(
        f"/signup?email={user.email}"
    )
    send_branded_email(
        subject="Dokončíš registraci na olaf?",
        template_base="emails/finish_signup",
        context={
            "user": user,
            "link": signup_link,
        },
        recipient_list=[user.email],
        fail_silently=True,
    )


def send_password_reset_email(user: User, token: PasswordResetToken) -> None:
    send_branded_email(
        subject="Obnovení hesla — olaf",
        template_base="emails/password_reset",
        context={
            "user": user,
            "link": _frontend_url(f"/reset-password/{token.token}"),
            "expires_hours": 1,
        },
        recipient_list=[user.email],
    )
