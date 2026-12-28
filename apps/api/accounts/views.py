from django.contrib.auth import authenticate, login, logout
from django.db import transaction
from django.middleware.csrf import get_token
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from .emails import (
    send_claim_account_email,
    send_password_reset_email,
    send_verification_email,
)
from .models import (
    EmailVerificationToken,
    OwnerHiddenPerson,
    PasswordResetToken,
    User,
)
from .serializers import (
    ClaimAccountSerializer,
    LoginSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    SignupSerializer,
    UserPublicProfileSerializer,
    UserSerializer,
    VerifyEmailSerializer,
)
from .throttles import (
    LoginThrottle,
    PasswordResetThrottle,
    RegisterThrottle,
    ResendVerificationThrottle,
    UserSearchThrottle,
)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([RegisterThrottle])
def signup(request: Request) -> Response:
    """Create a new user. Sends an email verification link. PRD §4.1.

    Take-over flow pro guest RSVP: pokud už existuje neověřený User
    s tímhle e-mailem (= dříve odeslal anonymní registraci na akci),
    nezakládáme duplikát a na účtu nic neměníme. Heslo ani údaje ze
    signup formuláře se nepoužijí — kdokoli zná cizí e-mail. Do schránky
    místo toho pošleme odkaz pro dokončení účtu (`claim_account`), kde si
    heslo nastaví až vlastník e-mailu. RSVPs zůstávají u účtu.
    """
    serializer = SignupSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data

    existing = User.objects.filter(email=data["email"]).first()
    take_over = existing is not None and not existing.email_verified
    if take_over:
        token = EmailVerificationToken.objects.create(user=existing)
        send_claim_account_email(existing, token)
        return Response(
            {
                "detail": (
                    "Tenhle e-mail už u nás známe z registrace na akci. "
                    "Poslali jsme ti odkaz — po kliknutí si nastavíš heslo "
                    "a účet dokončíš."
                ),
                "code": "takeover",
                "email": existing.email,
            },
            status=status.HTTP_201_CREATED,
        )
    else:
        user = User.objects.create_user(
            email=data["email"],
            password=data["password"],
            first_name=data["first_name"],
            last_name=data["last_name"],
            phone=data.get("phone", ""),
        )
    token = EmailVerificationToken.objects.create(user=user)
    send_verification_email(user, token)

    # Take-over (`code=takeover`) odpovídá výš, aby frontend ukázal jinou
    # hlášku než čerstvá registrace (user report 2026-09-11).
    return Response(
        {
            "detail": (
                "Účet je založený. Podívej se do e-mailu — po kliknutí na "
                "odkaz budeš rovnou přihlášený."
            ),
            "code": "created",
            "email": user.email,
        },
        status=status.HTTP_201_CREATED,
    )


# ---------------------------------------------------------------------------
# Dokončení účtu hosta (anonymní registrace na akci → účet)
# ---------------------------------------------------------------------------


def _claim_token_or_none(raw: str):
    """Použitelný token neověřeného aktivního účtu, jinak None."""
    token = (
        EmailVerificationToken.objects.select_related("user")
        .filter(token=raw or "")
        .first()
    )
    if (
        token is None
        or not token.is_usable
        or token.user.email_verified
        or not token.user.is_active
    ):
        return None
    return token


_CLAIM_INVALID = {
    "detail": (
        "Odkaz pro dokončení účtu je neplatný nebo vypršel. "
        "Nech si poslat nový."
    ),
    "code": "invalid_token",
}


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ResendVerificationThrottle])
def claim_account_request(request: Request) -> Response:
    """Pošle odkaz pro dokončení účtu na e-mail hosta. Vždy 202 —
    neprozradí, zda e-mail v systému je (proti enumeraci)."""
    email = (request.data.get("email") or "").strip().lower()
    if not email:
        return Response(
            {"detail": "E-mail je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    user = User.objects.filter(email=email).first()
    if user is not None and user.is_active and not user.email_verified:
        token = EmailVerificationToken.objects.create(user=user)
        send_claim_account_email(user, token)
    return Response(
        {
            "detail": (
                "Pokud k tomu e-mailu máme registraci bez účtu, poslali "
                "jsme na něj odkaz pro dokončení účtu. Zkontroluj schránku "
                "(i spam)."
            )
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def claim_account_preview(request: Request) -> Response:
    """Náhled pro stránku dokončení účtu — jen pro držitele tokenu
    (prokázaný přístup ke schránce). Vrací e-mail a komunity, do kterých
    může na základě potvrzených registrací vstoupit."""
    from workspaces.auto_membership import claimable_memberships

    token = _claim_token_or_none(request.data.get("token"))
    if token is None:
        return Response(_CLAIM_INVALID, status=status.HTTP_400_BAD_REQUEST)
    user = token.user
    return Response(
        {
            "email": user.email,
            "first_name": user.first_name,
            "communities": claimable_memberships(user),
        }
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def claim_account(request: Request) -> Response:
    """Dokončí účet hosta: ověří e-mail (token ze schránky), nastaví
    heslo, založí členství jen ve vybraných komunitách z potvrzených
    registrací (pravidla `workspaces.auto_membership`) a přihlásí.

    Ostatní nepoužité ověřovací a resetovací tokeny účtu se zneplatní.
    """
    from django.db import transaction
    from django.utils import timezone

    from workspaces.auto_membership import create_claimed_memberships

    serializer = ClaimAccountSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data

    with transaction.atomic():
        token = _claim_token_or_none(data["token"])
        if token is None:
            return Response(_CLAIM_INVALID, status=status.HTTP_400_BAD_REQUEST)
        # Zámek řádku: dvě souběžná dokončení stejným tokenem → jen jedno.
        token = EmailVerificationToken.objects.select_for_update().get(pk=token.pk)
        if not token.is_usable:
            return Response(_CLAIM_INVALID, status=status.HTTP_400_BAD_REQUEST)
        user = User.objects.select_for_update().get(pk=token.user_id)
        if user.email_verified:
            return Response(_CLAIM_INVALID, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(data["password"])
        user.email_verified = True
        user.save(update_fields=["password", "email_verified"])
        now = timezone.now()
        EmailVerificationToken.objects.filter(
            user=user, used_at__isnull=True
        ).update(used_at=now)
        PasswordResetToken.objects.filter(
            user=user, used_at__isnull=True
        ).update(used_at=now)

        joined = create_claimed_memberships(user, data["join_workspace_ids"])

    login(request, user)
    payload = UserSerializer(user, context={"request": request}).data
    payload["joined_workspace_ids"] = joined
    return Response(payload)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ResendVerificationThrottle])
def resend_verification(request: Request) -> Response:
    """Znovu-poslat verifikační mail. User request 2026-09-11: uživatel
    prošel anon RSVP -> signup upgrade, verify mail nedorazil nebo
    přehlédl, na login vidí jen „ověř mail" bez akce jak dál. Endpoint
    ho odblokuje: přijme e-mail, pokud existuje unverified user, vygeneruje
    nový EmailVerificationToken a pošle mail. Vrátí 202 vždy — neodhalí,
    jestli e-mail v systému existuje (proti enumeration).

    Rate-limit přes RegisterThrottle (stejný jako signup) — abusive
    resend flow nesmí zavalit inbox.
    """
    email = (request.data.get("email") or "").strip().lower()
    if not email:
        return Response(
            {"detail": "E-mail je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    user = User.objects.filter(email=email).first()
    # Best-effort: pokud user existuje a je unverified, pošle. Verified
    # / neexistující user dostane stejnou 202 odpověď.
    if user is not None and not user.email_verified:
        token = EmailVerificationToken.objects.create(user=user)
        if user.has_usable_password():
            send_verification_email(user, token)
        else:
            # Host bez hesla (anonymní registrace): samotné ověření by
            # ho nechalo bez hesla — pošleme odkaz pro dokončení účtu.
            send_claim_account_email(user, token)
    return Response(
        {
            "detail": (
                "Pokud ten e-mail máme, poslali jsme na něj nový "
                "verifikační odkaz. Zkontroluj prosím schránku (i spam)."
            )
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def verify_email(request: Request) -> Response:
    """Confirm an email verification token. PRD §4.1.

    Token je jednorázový. Druhé použití už použitého tokenu (dvojklik,
    druhá záložka, poštovní skener, který odkaz otevřel dřív) u účtu,
    který je už ověřený, vrací `already_verified` bez přihlášení —
    uživatel tak místo matoucí chyby vidí, že je hotovo, a přihlásí se
    sám. Řádek tokenu zamykáme, aby souběžné požadavky přihlásily
    nejvýš jednou.
    """
    serializer = VerifyEmailSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    with transaction.atomic():
        token = (
            EmailVerificationToken.objects.select_for_update()
            .filter(token=serializer.validated_data["token"])
            .first()
        )
        if token is None:
            return Response(
                {
                    "detail": (
                        "Odkaz pro ověření e-mailu není platný. "
                        "Nech si poslat nový."
                    ),
                    "code": "invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Uživatele čteme až po získání zámku: souběžný požadavek mohl
        # mezitím účet ověřit a join by vrátil zastaralý stav.
        user = User.objects.get(pk=token.user_id)
        if user.email_verified:
            # Už ověřeno (tímto nebo jiným odkazem). Nepřihlašujeme —
            # opakovaně otevřený nebo uniklý odkaz nesmí dát session.
            if token.used_at is None:
                token.mark_used()
            return Response(
                {
                    "detail": "E-mail je už ověřený. Můžeš se přihlásit.",
                    "code": "already_verified",
                },
                status=status.HTTP_200_OK,
            )

        if token.used_at is not None:
            return Response(
                {
                    "detail": (
                        "Odkaz pro ověření e-mailu už byl použitý. "
                        "Nech si poslat nový."
                    ),
                    "code": "invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if token.is_expired:
            return Response(
                {
                    "detail": (
                        "Platnost odkazu pro ověření e-mailu vypršela. "
                        "Nech si poslat nový."
                    ),
                    "code": "expired",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Účet bez hesla (host z registrace na akci) se dokončuje přes
        # `claim_account`, kde si nastaví heslo. Prosté ověření by z něj
        # udělalo ověřený účet bez hesla, který už dokončit nejde.
        # Token nespotřebujeme, aby fungoval na /dokoncit-ucet/<token>.
        if not user.has_usable_password():
            return Response(
                {
                    "detail": (
                        "Tenhle odkaz slouží k dokončení účtu. Otevři odkaz "
                        "z e-mailu „Dokonči svůj účet“, nebo si nový vyžádej "
                        "na stránce Dokončit účet."
                    ),
                    "code": "claim_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.email_verified = True
        user.save(update_fields=["email_verified"])
        token.mark_used()

    # Auto-login: user právě prokázal, že vlastní e-mailovou adresu,
    # takže mu rovnou dáme session. Odstraní zbytečný krok „a teď se
    # přihlas heslem, které jsi před chvílí zadal". User report
    # 2026-09-11.
    login(request, user)
    return Response(UserSerializer(user, context={"request": request}).data)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([LoginThrottle])
def login_view(request: Request) -> Response:
    """Authenticate and start a session. PRD §4.1."""
    serializer = LoginSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    email = serializer.validated_data["email"].lower().strip()
    password = serializer.validated_data["password"]

    user = authenticate(request, username=email, password=password)
    if user is None:
        return Response(
            {"detail": "Invalid email or password."},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if not user.email_verified:
        # Frontend rozlišuje "wrong pass" vs "verify email" podle `code`,
        # aby mohl u druhého případu nabídnout „Poslat verifikační mail
        # znovu" (endpoint /verify/resend/). User report 2026-09-11:
        # uživatel co prošel anon RSVP -> signup upgrade dostal verify
        # mail, ale bez CTA se nezorientoval a zůstal zablokovaný.
        return Response(
            {
                "detail": (
                    "Nejdřív ověř e-mailovou adresu. Poslali jsme ti "
                    "potvrzovací mail — klikni v něm na odkaz a přihlas se "
                    "znovu."
                ),
                "code": "email_not_verified",
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    login(request, user)
    return Response(UserSerializer(user).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def logout_view(request: Request) -> Response:
    """End the session."""
    logout(request)
    return Response({"detail": "Logged out."})


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def me(request: Request) -> Response:
    """Return or update the current authenticated user.

    PATCH respects the serializer's read_only fields (id, email,
    email_verified, date_joined cannot be changed here).
    """
    if request.method == "GET":
        return Response(UserSerializer(request.user, context={"request": request}).data)

    serializer = UserSerializer(
        request.user,
        data=request.data,
        partial=True,
        context={"request": request},
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


# Max 8 MB per upload — kromě toho image_utils.downscale_upload resampluje
# velké JPEGy z mobilu na rozumnou velikost, takže DB ani Azure Blob
# nedostanou 12 MP fotku v plné velikosti.
USER_AVATAR_MAX_BYTES = 8 * 1024 * 1024


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def me_avatar(request: Request) -> Response:
    """Upload / delete vlastní profilové fotky.

    Stejný pattern jako workspace_logo — multipart POST s polem `avatar`
    (nebo `image`), v `image_utils.downscale_upload` se ořeže na rozumnou
    velikost a uloží přes django-storages (FS dev / Azure Blob prod).
    DELETE smaže soubor + vyprázdní field. Vrací aktuální UserSerializer.
    """
    user = request.user

    if request.method == "DELETE":
        if user.avatar:
            user.avatar.delete(save=False)
            user.avatar = None
            user.save(update_fields=["avatar"])
        return Response(UserSerializer(user, context={"request": request}).data)

    upload = request.FILES.get("avatar") or request.FILES.get("image")
    if not upload:
        return Response(
            {"detail": "Soubor je povinný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > USER_AVATAR_MAX_BYTES:
        mb = USER_AVATAR_MAX_BYTES // (1024 * 1024)
        return Response(
            {"detail": f"Obrázek je moc velký — maximum je {mb} MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from events.image_utils import UnsupportedImageError, downscale_upload

    try:
        processed = downscale_upload(upload)
    except UnsupportedImageError as exc:
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if user.avatar:
        user.avatar.delete(save=False)
    user.avatar = processed
    # Reset focal + zoom na defaults — stará poloha by na nové fotce
    # nedávala smysl. Frontend hned poté otevře editor, kde si user
    # nastaví, jak má být obrázek zarámovaný. Konvence 0-100 % focal
    # + 100-300 % zoom (stejná jako hero editor).
    user.avatar_focal_x = 50.0
    user.avatar_focal_y = 50.0
    user.avatar_zoom = 100.0
    user.save(
        update_fields=[
            "avatar",
            "avatar_focal_x",
            "avatar_focal_y",
            "avatar_zoom",
        ]
    )
    return Response(UserSerializer(user, context={"request": request}).data)


@api_view(["GET"])
@permission_classes([AllowAny])
def user_public_profile(request: Request, user_key: str) -> Response:
    """Veřejný profil daného usera. Path param `user_key` může být buď
    `profile_slug` (canonical URL od 2026-09-11), nebo numerické user
    ID (backward compat pro linky vytvořené před rename).

    Auth chování viz UserPublicProfileSerializer docstring.
    """
    # Numerické ID → lookup by pk (backward compat)
    if user_key.isdigit():
        target = User.objects.filter(pk=int(user_key)).first()
    else:
        target = User.objects.filter(profile_slug=user_key).first()
    if target is None:
        return Response(
            {"detail": "Uživatel neexistuje."},
            status=status.HTTP_404_NOT_FOUND,
        )
    serializer = UserPublicProfileSerializer(
        target, context={"request": request}
    )
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([UserSearchThrottle])
def user_search(request: Request) -> Response:
    """Global search across users. Auth-only endpoint pro pickery
    v Tvůrci — přidání spolutvůrce k akci, přidání spolutvůrce do
    komunity, tag people na organizera. Vrací kompaktní karty
    (avatar, jméno, e-mail, komunity které sdílíme).

    ## Query
    - `q` — search string, min 2 chars. Splits on whitespace, all tokens
      must match (AND) buď v `first_name`, `last_name`, `display_name`,
      nebo `email`.

    ## Response
    Seznam do 20 uživatelů, order:
    1. Exact email match (i case-insensitive) na první místo
    2. Uživatelé se kterými sdílím workspace (owner/admin/member)
    3. Ostatní matches

    ## Privacy
    E-mail se vrací vždycky (search pole = e-mail je expected — user
    ho zadal aby ho našel). Avatar se vrací jen když je user má
    `profile_show_avatar=True`, JINAK když sdílíme workspace (kontext
    role-based access). Sebe ze search výsledků vyfiltruji.
    """
    from django.db.models import Q

    from workspaces.models import WorkspaceMember

    q = (request.GET.get("q") or "").strip()
    if len(q) < 2:
        return Response([])

    tokens = q.split()
    query = Q()
    for token in tokens:
        query &= (
            Q(first_name__icontains=token)
            | Q(last_name__icontains=token)
            | Q(display_name__icontains=token)
            | Q(email__icontains=token)
        )
    matches = list(
        User.objects.filter(query)
        .exclude(pk=request.user.pk)
        .order_by("first_name", "last_name")[:40]
    )
    if not matches:
        return Response([])

    # Bulk-load workspace memberships pro relevance ranking + shared-
    # workspace badges. Zdroj: WorkspaceMember filtered na aktuálního
    # usera + kandidáty. Pro každého kandidáta pak sesbírám workspace-y
    # kde jsme oba aktivní členové.
    my_ws_ids = set(
        WorkspaceMember.objects.filter(
            user=request.user, status=WorkspaceMember.STATUS_ACTIVE
        ).values_list("workspace_id", flat=True)
    )
    candidate_memberships = WorkspaceMember.objects.filter(
        user__in=matches,
        workspace_id__in=my_ws_ids,
        status=WorkspaceMember.STATUS_ACTIVE,
    ).select_related("workspace")
    shared_by_user: dict[int, list[dict]] = {}
    for m in candidate_memberships:
        shared_by_user.setdefault(m.user_id, []).append(
            {
                "slug": m.workspace.slug,
                "name": m.workspace.name,
                "role": m.role,
            }
        )

    q_lower = q.lower()

    def rank(u: User) -> tuple:
        exact_email = 0 if u.email.lower() == q_lower else 1
        has_shared = 0 if u.pk in shared_by_user else 1
        return (exact_email, has_shared)

    matches.sort(key=rank)
    matches = matches[:20]

    results = []
    for u in matches:
        shared = shared_by_user.get(u.pk, [])
        avatar_visible = u.profile_show_avatar or bool(shared)
        results.append(
            {
                "id": u.pk,
                "profile_slug": u.profile_slug,
                "email": u.email,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "full_name": u.get_full_name(),
                "display_name": u.display_name,
                "avatar": {
                    "url": u.avatar.url if (u.avatar and avatar_visible) else "",
                    "focal_x": u.avatar_focal_x,
                    "focal_y": u.avatar_focal_y,
                    "zoom": u.avatar_zoom,
                    "slug": u.profile_slug,
                }
                if u.avatar and avatar_visible
                else None,
                "shared_workspaces": shared,
            }
        )
    return Response(results)


@api_view(["GET"])
@permission_classes([AllowAny])
def csrf(request: Request) -> Response:
    """Issue a CSRF token cookie. SPA hits this once on app boot.

    Calling get_token() marks the response for a CSRF cookie set.
    """
    get_token(request)
    return Response({"detail": "ok"})


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([PasswordResetThrottle])
def password_reset_request(request: Request) -> Response:
    """Send a password-reset email. Always returns 200 to avoid leaking emails."""
    serializer = PasswordResetRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    email = serializer.validated_data["email"].lower().strip()
    try:
        user = User.objects.get(email=email, is_active=True)
    except User.DoesNotExist:
        user = None

    if user is not None:
        token = PasswordResetToken.objects.create(user=user)
        send_password_reset_email(user, token)

    return Response(
        {"detail": "If an account exists for that email, a reset link has been sent."}
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def password_reset_confirm(request: Request) -> Response:
    """Set a new password given a valid token."""
    serializer = PasswordResetConfirmSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
        token = PasswordResetToken.objects.select_related("user").get(
            token=serializer.validated_data["token"]
        )
    except PasswordResetToken.DoesNotExist:
        return Response(
            {"detail": "Invalid or expired reset link."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not token.is_usable:
        return Response(
            {"detail": "Invalid or expired reset link."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    token.user.set_password(serializer.validated_data["password"])
    token.user.save(update_fields=["password"])
    token.mark_used()

    return Response({"detail": "Password updated. You can now log in."})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def me_todo(request: Request) -> Response:
    """Dashboard "Čeká na tebe" feed — concrete items the user still owes.

    Kinds:
      - payment: paid event whose RSVP.payment_status is still "pending".
      - document: a required event.required_documents entry that is
        missing, or whose latest upload the organizer rejected
        (`doc_state` = "missing" / "rejected" + `reject_reason`).
      - contract: the event's contract waits for the participant —
        sent for signing (`signing_url`), or rejected / expired so the
        participant has to ask the organizer to send it again.

    Document and contract states come from `events.requirements`, shared
    with the registration overview.

    Each item carries the workspace + event slugs so the dashboard can
    link straight to the public landing where the QR + upload panels
    already render.
    """
    from events.models import RSVP
    from events.requirements import (
        DOC_ACTION_STATES,
        contract_needs_action,
        contract_state,
        is_self_managed,
        payment_needs_action,
        required_document_states,
    )
    from workspaces.models import WorkspaceMember

    items: list[dict] = []

    rsvps = (
        RSVP.objects.filter(user=request.user)
        .exclude(status__in=[RSVP.STATUS_CANCELLED, RSVP.STATUS_NO])
        .select_related("event", "event__workspace")
    )

    # Workspace, ve kterých je user owner/admin — todo dluží jen jako
    # běžný účastník, ne jako tvůrce / správce vlastní akce. User report
    # 2026-06-26: „když jsem organizátor nebo tvůrce, nemusím dokládat
    # ty dokumenty co jsou v nastavení události".
    admin_workspace_ids = set(
        WorkspaceMember.objects.filter(
            user=request.user,
            role__in=[
                WorkspaceMember.ROLE_OWNER,
                WorkspaceMember.ROLE_ADMIN,
            ],
        ).values_list("workspace_id", flat=True)
    )

    for rsvp in rsvps:
        event = rsvp.event

        # Skip self-managed events — owner/admin nemusí sám sobě dokládat
        # ani platit, je-li označen jako organizátor nebo má roli ve
        # workspace-u akce.
        if is_self_managed(rsvp, admin_workspace_ids):
            continue

        # Payment todo
        if payment_needs_action(rsvp):
            items.append({
                "kind": "payment",
                "rsvp_id": rsvp.id,
                "workspace_slug": event.workspace.slug,
                "workspace_name": event.workspace.name,
                "event_slug": event.slug,
                "event_title": event.title,
                "event_starts_at": event.starts_at,
                "amount": str(rsvp.payment_due_amount),
                "currency": rsvp.payment_currency or "CZK",
                "variable_symbol": rsvp.variable_symbol,
                "iban": event.workspace.payment_iban,
            })

        base = {
            "rsvp_id": rsvp.id,
            "workspace_slug": event.workspace.slug,
            "workspace_name": event.workspace.name,
            "event_slug": event.slug,
            "event_title": event.title,
            "event_starts_at": event.starts_at,
        }

        # Contract todo
        contract = contract_state(rsvp)
        if contract_needs_action(contract):
            items.append({
                "kind": "contract",
                **base,
                "contract_status": contract["status"],
                "signing_url": contract["signing_url"],
            })

        # Document todos — missing or rejected (re-upload needed)
        for doc in required_document_states(rsvp):
            if doc["state"] not in DOC_ACTION_STATES:
                continue
            items.append({
                "kind": "document",
                **base,
                "doc_key": doc["key"],
                "doc_label": doc["label"],
                "doc_state": doc["state"],
                "reject_reason": doc["reject_reason"],
            })

    # Group by event for the UI — payment first, then contract, then docs
    # (alpha by label).
    kind_order = {"payment": 0, "contract": 1, "document": 2}
    items.sort(key=lambda i: (
        kind_order[i["kind"]],
        i["event_starts_at"],
        i.get("doc_label", ""),
    ))
    return Response(items)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def billing_profiles_list(request: Request) -> Response:
    """CRUD list for the current user's billing profiles."""
    from .models import BillingProfile
    from .serializers import BillingProfileSerializer

    if request.method == "GET":
        qs = BillingProfile.objects.filter(user=request.user)
        return Response(BillingProfileSerializer(qs, many=True).data)

    serializer = BillingProfileSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    profile = serializer.save(user=request.user)
    # If this is the user's first profile, make it default automatically.
    if (
        not profile.is_default
        and BillingProfile.objects.filter(user=request.user).count() == 1
    ):
        profile.is_default = True
        profile.save(update_fields=["is_default"])
    return Response(
        BillingProfileSerializer(profile).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def billing_profile_detail(request: Request, profile_id: int) -> Response:
    """Retrieve / update / delete one billing profile."""
    from .models import BillingProfile
    from .serializers import BillingProfileSerializer

    try:
        profile = BillingProfile.objects.get(pk=profile_id, user=request.user)
    except BillingProfile.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        return Response(BillingProfileSerializer(profile).data)
    if request.method == "DELETE":
        was_default = profile.is_default
        profile.delete()
        # If we removed the default and there's another profile around,
        # promote the most recent one so the user always has a default.
        if was_default:
            remaining = (
                BillingProfile.objects.filter(user=request.user)
                .order_by("-created_at")
                .first()
            )
            if remaining:
                remaining.is_default = True
                remaining.save(update_fields=["is_default"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    serializer = BillingProfileSerializer(
        profile, data=request.data, partial=True
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


# ---------------------------------------------------------------------------
# Web Push subscriptions
# ---------------------------------------------------------------------------


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def push_subscriptions(request: Request) -> Response:
    """List or register web-push subscriptions for the current user.

    GET — small payload per device for the settings UI.
    POST body — { endpoint, keys: { p256dh, auth }, user_agent? } as
    produced by PushManager.subscribe(). Endpoint is the natural
    key — re-subscribing the same browser updates the existing row
    instead of creating a duplicate.
    """
    from .models import PushSubscription

    user = request.user

    if request.method == "GET":
        out = [
            {
                "id": s.pk,
                "user_agent": s.user_agent,
                "created_at": s.created_at,
                "last_used_at": s.last_used_at,
            }
            for s in user.push_subscriptions.all()
        ]
        return Response(out)

    from django.conf import settings as dj_settings

    if not dj_settings.VAPID_PUBLIC_KEY:
        return Response(
            {"detail": "Web Push není v tomto prostředí nastaveno."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    endpoint = (request.data.get("endpoint") or "").strip()
    keys = request.data.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    user_agent = (request.data.get("user_agent") or "")[:300]
    if not (endpoint and p256dh and auth):
        return Response(
            {"detail": "Chybí endpoint nebo klíče."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    sub, _ = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "user": user,
            "p256dh": p256dh,
            "auth": auth,
            "user_agent": user_agent,
        },
    )
    return Response(
        {
            "id": sub.pk,
            "user_agent": sub.user_agent,
            "created_at": sub.created_at,
            "last_used_at": sub.last_used_at,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def push_subscription_detail(request: Request, sub_id: int) -> Response:
    from .models import PushSubscription

    try:
        sub = PushSubscription.objects.get(pk=sub_id, user=request.user)
    except PushSubscription.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    sub.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def push_test(request: Request) -> Response:
    """Fire a sample notification at every device the caller has
    registered. Lets owners verify the install + permission flow.

    Returns diagnostic info so we can distinguish "no subscriptions
    saved on the backend" (browser subscribed but POST failed) from
    "VAPID misconfigured" (subscriptions exist but send fails)."""
    from django.conf import settings as dj_settings

    from notifications.push import send_push_to_user

    sub_count = request.user.push_subscriptions.count()
    sent = send_push_to_user(
        request.user,
        title="olaf — test push",
        body="Push notifikace fungují. 👋",
        url="/dashboard",
        tag="test",
    )
    return Response(
        {
            "sent": sent,
            "subscriptions": sub_count,
            "vapid_configured": bool(dj_settings.VAPID_PUBLIC_KEY)
            and bool(dj_settings.VAPID_PRIVATE_KEY),
        }
    )


# ---------------------------------------------------------------------------
# Third-party integrations — user-scoped tokens for fetching content
# from Notion / future OAuth providers. Token is stored encrypted; the
# raw value never crosses back to the frontend.
# ---------------------------------------------------------------------------


@api_view(["GET", "PUT", "DELETE"])
@permission_classes([IsAuthenticated])
def notion_integration(request: Request) -> Response:
    """Manage the calling user's Notion integration token.

    GET → { connected: bool }
    PUT { token } → store the encrypted token, returns { connected: true }
    DELETE → wipe the token, returns { connected: false }

    The token itself is never echoed back. Frontend only ever learns
    whether the integration is set up.
    """
    from .integrations import encrypt_token

    user = request.user

    if request.method == "GET":
        return Response(
            {"connected": bool(user.notion_integration_token_encrypted)}
        )

    if request.method == "DELETE":
        user.notion_integration_token_encrypted = ""
        user.save(update_fields=["notion_integration_token_encrypted"])
        return Response({"connected": False})

    # PUT
    raw = (request.data.get("token") or "").strip()
    if not raw:
        return Response(
            {"token": "Token nesmí být prázdný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Notion internal-integration tokens are `secret_…` prefixed and
    # at least ~50 chars. Cheap shape check so we don't accept obvious
    # nonsense and have to find out at API-call time.
    if not raw.startswith(("secret_", "ntn_")) or len(raw) < 40:
        return Response(
            {
                "token": (
                    "Tohle nevypadá jako platný Notion integration token "
                    "(očekáváme prefix `secret_` nebo `ntn_`). Vygeneruj "
                    "ho v notion.so/profile/integrations."
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    user.notion_integration_token_encrypted = encrypt_token(raw)
    user.save(update_fields=["notion_integration_token_encrypted"])
    return Response({"connected": True})


@api_view(["GET", "PUT", "DELETE"])
@permission_classes([IsAuthenticated])
def anthropic_integration(request: Request) -> Response:
    """Manage the calling user's Anthropic API key.

    Per-user so each creator's LLM calls go on their own bill. Same
    contract as the Notion endpoint:
      GET → { connected }
      PUT { token } → { connected: true }
      DELETE → { connected: false }
    The raw key is never echoed back to the client.
    """
    from .integrations import encrypt_token

    user = request.user

    if request.method == "GET":
        return Response({"connected": bool(user.anthropic_api_key_encrypted)})

    if request.method == "DELETE":
        user.anthropic_api_key_encrypted = ""
        user.save(update_fields=["anthropic_api_key_encrypted"])
        return Response({"connected": False})

    raw = (request.data.get("token") or "").strip()
    if not raw:
        return Response(
            {"token": "API key nesmí být prázdný."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not raw.startswith("sk-ant-") or len(raw) < 40:
        return Response(
            {
                "token": (
                    "Tohle nevypadá jako platný Anthropic API key "
                    "(očekáváme prefix `sk-ant-`). Vygeneruj ho v "
                    "console.anthropic.com → API Keys → Create."
                ),
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    user.anthropic_api_key_encrypted = encrypt_token(raw)
    user.save(update_fields=["anthropic_api_key_encrypted"])
    return Response({"connected": True})


# ---------------------------------------------------------------------------
# Lidé — proto-CRM list of everyone who has RSVPed to creator's events
# ---------------------------------------------------------------------------


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def creator_references(request: Request) -> Response:
    """Aggregate view — všechny zpětné vazby napříč akcemi ve všech
    workspacech, kde je user owner. Frontend `/tvurce/reference` z toho
    rendruje tabulku s toggle „zveřejnit / skrýt".
    """
    from events.models import EventFeedback
    from events.serializers import EventFeedbackSerializer
    from workspaces.models import WorkspaceMember

    owned_ws_ids = list(
        WorkspaceMember.objects.filter(
            user=request.user, role=WorkspaceMember.ROLE_OWNER
        ).values_list("workspace_id", flat=True)
    )
    if not owned_ws_ids:
        return Response([])

    qs = (
        EventFeedback.objects.filter(event__workspace_id__in=owned_ws_ids)
        .select_related("event", "event__workspace")
        .order_by("-created_at")
    )
    return Response(EventFeedbackSerializer(qs, many=True).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def creator_people(request: Request) -> Response:
    """Deduped list of users who've RSVPed (non-cancelled) to any event
    in a workspace the caller owns. One row per user with aggregate
    counts so the table reads at a glance.
    """
    from django.db.models import Count, Max, Q

    from events.models import RSVP
    from workspaces.models import WorkspaceMember

    owned_ws_ids = list(
        WorkspaceMember.objects.filter(
            user=request.user, role=WorkspaceMember.ROLE_OWNER
        ).values_list("workspace_id", flat=True)
    )
    if not owned_ws_ids:
        return Response([])

    scope = Q(rsvps__event__workspace_id__in=owned_ws_ids) & ~Q(
        rsvps__status=RSVP.STATUS_CANCELLED
    )
    # Owner can hide individual people from their Lidé view via the
    # /people/<uid>/hide/ endpoint. We exclude those here. The hidden
    # list is surfaced separately via /people/hidden/ for restore.
    hidden_ids = OwnerHiddenPerson.objects.filter(
        owner=request.user
    ).values_list("target_id", flat=True)
    qs = (
        User.objects.filter(scope)
        .exclude(id__in=hidden_ids)
        .distinct()
        .annotate(
            event_count=Count("rsvps", distinct=True, filter=scope),
            last_rsvp_at=Max("rsvps__created_at", filter=scope),
        )
        .order_by("-last_rsvp_at", "last_name", "first_name")
    )

    from discussions.serializers import _author_avatar_payload

    out = [
        {
            "user_id": u.id,
            "profile_slug": u.profile_slug,
            "full_name": u.get_full_name() or u.email,
            "email": u.email,
            "phone": u.phone,
            "event_count": int(u.event_count or 0),
            "last_rsvp_at": u.last_rsvp_at,
            "avatar": _author_avatar_payload(u, request),
        }
        for u in qs
    ]
    return Response(out)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def creator_person_detail(request: Request, user_id: int) -> Response:
    """Full profile of one person + their RSVP history on the caller's
    events. Access-checked: must have at least one RSVP on an event
    in a workspace the caller owns."""
    from events.models import RSVP
    from workspaces.models import WorkspaceMember

    owned_ws_ids = list(
        WorkspaceMember.objects.filter(
            user=request.user, role=WorkspaceMember.ROLE_OWNER
        ).values_list("workspace_id", flat=True)
    )

    try:
        person = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    shared_rsvps = (
        RSVP.objects.filter(user=person, event__workspace_id__in=owned_ws_ids)
        .select_related("event", "event__workspace")
        .order_by("-created_at")
    )
    # V2 — also surface this person's memberships in the caller's
    # workspaces, so the Lidé dialog can show per-workspace role +
    # remove button. Include removed members so the owner sees a
    # complete picture.
    memberships = (
        WorkspaceMember.objects.filter(
            user=person, workspace_id__in=owned_ws_ids
        )
        .select_related("workspace")
        .order_by("workspace__name")
    )

    # Access check: caller must have either an RSVP OR a membership
    # row for this person in one of their workspaces.
    if not shared_rsvps.exists() and not memberships.exists():
        return Response(status=status.HTTP_404_NOT_FOUND)

    return Response(
        {
            "user_id": person.id,
            "profile_slug": person.profile_slug,
            "first_name": person.first_name,
            "last_name": person.last_name,
            "full_name": person.get_full_name() or person.email,
            "email": person.email,
            "phone": person.phone,
            "address": {
                "street": person.address_street,
                "city": person.address_city,
                "zip": person.address_zip,
                "country": person.address_country,
                "legacy": person.address,
            },
            "emergency_contact": {
                "name": person.emergency_contact_name,
                "phone": person.emergency_contact_phone,
                "relationship": person.emergency_contact_relationship,
            },
            "events": [
                {
                    "workspace_slug": r.event.workspace.slug,
                    "event_slug": r.event.slug,
                    "event_title": r.event.title,
                    "event_starts_at": r.event.starts_at,
                    "rsvp_status": r.status,
                    "rsvp_created_at": r.created_at,
                }
                for r in shared_rsvps
            ],
            "memberships": [
                {
                    "workspace_slug": m.workspace.slug,
                    "workspace_name": m.workspace.name,
                    "role": m.role,
                    "status": m.status,
                    "joined_at": m.joined_at,
                }
                for m in memberships
            ],
        }
    )


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
def creator_person_hide(request: Request, user_id: int) -> Response:
    """Hide / unhide a person from the caller's Lidé view.

    POST → upsert OwnerHiddenPerson(owner=caller, target=user_id).
    DELETE → remove that row (restore visibility).

    Idempotent both directions. We don't access-check beyond "user_id
    refers to a real User" — hiding someone you've never seen is
    harmless and might prevent them from appearing later if they
    register for one of your events. (Think of it as a permanent
    block on your own Lidé view.)
    """
    try:
        target = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if target.id == request.user.id:
        return Response(
            {"detail": "Sebe nemůžeš skrýt — Lidé tě stejně neukazují."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "POST":
        OwnerHiddenPerson.objects.get_or_create(
            owner=request.user, target=target
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    # DELETE — unhide
    OwnerHiddenPerson.objects.filter(
        owner=request.user, target=target
    ).delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def creator_person_purge(request: Request, user_id: int) -> Response:
    """Permanently scrub this person from the caller's Olaf universe.

    Heavier hammer than hide(): removes every caller-scoped trace of
    the target so they can't pop back into Lidé via a stray RSVP. The
    target's User account itself stays intact — they may be active in
    other creators' workspaces, and we're not in the business of
    deleting accounts we don't own.

    Cascades, all scoped to caller-owned workspaces:
      - cancel non-cancelled RSVPs on caller's events (status → cancelled,
        cancellation_reason='owner_purge'). Past RSVPs / payments stay
        for audit but the row no longer counts as "active".
      - delete PersonProfile rows (notes + tag links the caller wrote).
      - delete WorkspaceMember rows of any status (member of caller's
        workspace? gone).
      - delete the OwnerHiddenPerson row (no longer needed — they
        won't re-appear in creator_people without RSVPs).

    Returns 204 on success. Idempotent — re-running yields a clean 204
    even if there's nothing left to delete. Owner can't purge
    themselves.
    """
    from django.db import transaction

    from events.models import RSVP
    from workspaces.models import PersonProfile, WorkspaceMember

    try:
        target = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)

    if target.id == request.user.id:
        return Response(
            {"detail": "Sebe nemůžeš trvale odstranit."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    owned_ws_ids = list(
        WorkspaceMember.objects.filter(
            user=request.user, role=WorkspaceMember.ROLE_OWNER
        ).values_list("workspace_id", flat=True)
    )

    with transaction.atomic():
        # 1. Cancel target's non-cancelled RSVPs on caller's events.
        active_rsvps = RSVP.objects.filter(
            user=target, event__workspace_id__in=owned_ws_ids
        ).exclude(status=RSVP.STATUS_CANCELLED)
        for rsvp in active_rsvps:
            rsvp.cancel(reason=RSVP.CANCELLATION_OWNER)

        # 2. Drop CRM annotations (notes + tag links) the caller wrote.
        PersonProfile.objects.filter(
            user=target, workspace_id__in=owned_ws_ids
        ).delete()

        # 3. Drop membership rows in caller's workspaces.
        WorkspaceMember.objects.filter(
            user=target,
            workspace_id__in=owned_ws_ids,
        ).exclude(
            # Never auto-purge an admin/owner — guards against an
            # accidental nuke of an explicit role. If user wants to
            # remove an admin, they go through demote → remove flow.
            role__in=[WorkspaceMember.ROLE_ADMIN, WorkspaceMember.ROLE_OWNER]
        ).delete()

        # 4. Drop the hidden marker — they won't show up in
        # creator_people anyway (RSVPs cancelled + membership gone).
        OwnerHiddenPerson.objects.filter(
            owner=request.user, target=target
        ).delete()

    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def creator_hidden_people(request: Request) -> Response:
    """List people the caller has hidden from their Lidé view.

    Surfaced as a collapsible "Skrytí lidé (N)" section in the UI with
    a per-row "Vrátit" button. Slim payload — full detail still goes
    through /people/<uid>/.
    """
    rows = (
        OwnerHiddenPerson.objects.filter(owner=request.user)
        .select_related("target")
        .order_by("-hidden_at")
    )
    return Response(
        [
            {
                "user_id": h.target.id,
                "full_name": h.target.get_full_name() or h.target.email,
                "email": h.target.email,
                "hidden_at": h.hidden_at,
            }
            for h in rows
        ]
    )


# ---------------------------------------------------------------------------
# Personal access tokens — used by external clients (mountain-guide skill,
# CLI scripts) to call the JSON API with `Authorization: Bearer <token>`.
# ---------------------------------------------------------------------------


def _serialize_api_token(token, *, include_key: bool = False) -> dict:
    """Token metadata for the settings UI. Plaintext key is included
    exactly once on creation; subsequent GETs never expose it (only
    prefix for identification)."""
    data = {
        "id": token.id,
        "label": token.label,
        "prefix": token.prefix,
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "revoked_at": token.revoked_at,
        "is_active": token.is_active,
    }
    if include_key:
        data["key"] = token.key
    return data


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def api_tokens(request: Request) -> Response:
    """List the current user's API tokens (GET) or issue a new one (POST).

    POST body: {"label": "mountain-guide laptop"} — short nickname so
    the user can tell tokens apart in /settings/integrations/.
    Response includes the plaintext key once; afterwards GET only
    returns the prefix.
    """
    from .models import APIToken

    if request.method == "GET":
        qs = APIToken.objects.filter(user=request.user)
        return Response([_serialize_api_token(t) for t in qs])

    label = (request.data.get("label") or "").strip()
    if not label:
        return Response(
            {"label": "Vyplň prosím název tokenu."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(label) > 80:
        return Response(
            {"label": "Název je moc dlouhý (max 80 znaků)."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    token = APIToken.objects.create(user=request.user, label=label)
    return Response(
        _serialize_api_token(token, include_key=True),
        status=status.HTTP_201_CREATED,
    )


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def api_token_detail(request: Request, token_id: int) -> Response:
    """Revoke a token. Soft delete — sets revoked_at so the audit
    trail of which tokens existed survives, but the token stops
    authenticating immediately."""
    from .models import APIToken

    try:
        token = APIToken.objects.get(pk=token_id, user=request.user)
    except APIToken.DoesNotExist:
        return Response(status=status.HTTP_404_NOT_FOUND)
    token.revoke()
    return Response(status=status.HTTP_204_NO_CONTENT)
