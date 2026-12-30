"""Data MCP vrstvy: evidence klientů, audit a sdílené počítadlo limitů.

Nic z toho neobsahuje tokeny, argumenty nástrojů, výsledky ani IP adresy.
"""
from __future__ import annotations

import hashlib
import json
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from oauth2_provider.settings import oauth2_settings


class McpClient(models.Model):
    """Klient zaregistrovaný dynamickou registrací (RFC 7591).

    Jen tito klienti podléhají automatickému úklidu; aplikace založené
    jinak (např. v adminu) se úklidem nikdy nemažou.
    """

    application = models.OneToOneField(
        oauth2_settings.APPLICATION_MODEL, on_delete=models.CASCADE, related_name="mcp_client"
    )
    registered_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"MCP klient {self.application.client_id}"


class McpAuditEvent(models.Model):
    """Auditní záznam MCP a OAuth událostí bez citlivých údajů."""

    class Kind(models.TextChoices):
        CLIENT_REGISTERED = "client.registered", "Registrace klienta"
        CLIENT_DELETED = "client.deleted", "Smazání nepoužívaného klienta"
        CONSENT_GRANTED = "consent.granted", "Udělení souhlasu"
        CONSENT_DENIED = "consent.denied", "Odmítnutí souhlasu"
        TOKEN_ISSUED = "token.issued", "Vydání tokenu"
        TOKEN_REFRESHED = "token.refreshed", "Obnovení tokenu"
        TOKEN_FAILED = "token.failed", "Neúspěšná žádost o token"
        TOKEN_REVOKED = "token.revoked", "Odvolání tokenu klientem"
        CONNECTION_REVOKED = "connection.revoked", "Odvolání připojení uživatelem"
        TOOL_READ = "tool.read", "Čtecí nástroj"
        TOOL_WRITE = "tool.write", "Zápisový nástroj"
        RATE_LIMITED = "rate.limited", "Překročení limitu"
        PROMPT_READ = "prompt.read", "Načtení skillu (prompt)"
        CONFIRMATION_APPROVED = "confirmation.approved", "Schválení změny uživatelem"
        CONFIRMATION_REJECTED = "confirmation.rejected", "Odmítnutí změny uživatelem"

    class Outcome(models.TextChoices):
        OK = "ok", "Úspěch"
        DENIED = "denied", "Odepřeno"
        ERROR = "error", "Chyba"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    outcome = models.CharField(max_length=8, choices=Outcome.choices, default=Outcome.OK)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # Textově, aby záznam přežil smazání klienta.
    client_id = models.CharField(max_length=100, blank=True)
    client_name = models.CharField(max_length=100, blank=True)
    tool = models.CharField(max_length=64, blank=True)
    scopes = models.CharField(max_length=200, blank=True)
    # Jen strojový kód (např. invalid_grant, input_invalid), nikdy text z požadavku.
    detail = models.CharField(max_length=64, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["kind", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.outcome}"


class McpRateCounter(models.Model):
    """Počítadlo pevného okna sdílené všemi procesy (přes databázi)."""

    key = models.CharField(max_length=128)
    window_start = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["key", "window_start"], name="olaf_mcp_rate_key_window")
        ]
        indexes = [models.Index(fields=["window_start"])]

    def __str__(self) -> str:
        return f"{self.key} @ {self.window_start:%Y-%m-%d %H:%M}"


# --- skilly (A7, A8) ---------------------------------------------------------
SKILL_CODE_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
MAX_SKILL_CONTENT_BYTES = 60_000
MAX_SKILL_DESCRIPTION = 1000
# Řídicí, neviditelné a bidi znaky by mohly skrýt text před schvalovatelem.
FORBIDDEN_CHARS_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


class SkillQuerySet(models.QuerySet):
    def delete(self):
        # Kaskáda by jinak smazala i publikované verze mimo jejich ochranu.
        if SkillVersion.objects.filter(skill__in=self, status=SkillVersion.Status.PUBLISHED).exists():
            raise ValidationError("Skill s publikovanou verzí nelze smazat; vypněte ho.")
        return super().delete()


class Skill(models.Model):
    """Skill distribuovaný přes MCP. Obsah je ve verzích (SkillVersion).

    Uživatelům se doručuje jen ``published_version``; koncepty nikdy.
    """

    code = models.CharField(
        "kód",
        max_length=64,
        unique=True,
        validators=[RegexValidator(SKILL_CODE_RE, "Jen malá písmena, číslice a pomlčky.")],
        help_text="Název promptu v MCP, např. ukazkovy-skill. Po vytvoření se nemění.",
    )
    domain = models.CharField(
        "doména",
        max_length=32,
        blank=True,
        default="",
        validators=[RegexValidator(r"^[a-z][a-z0-9_]{0,30}$", "Kód domény MCP, např. training.")],
        help_text="Kód domény MCP (např. events, training); prázdné = jediná doména nasazení "
        "(při více doménách se takový skill nedoručuje). Skill dostane jen token se čtecím "
        "scope té domény. Po vytvoření se nemění.",
    )
    is_active = models.BooleanField(
        "aktivní",
        default=True,
        help_text="Vypnutý skill okamžitě zmizí všem uživatelům.",
    )
    published_version = models.ForeignKey(
        "SkillVersion",
        verbose_name="publikovaná verze",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SkillQuerySet.as_manager()

    class Meta:
        verbose_name = "skill"
        verbose_name_plural = "skilly"
        ordering = ["code"]

    def __str__(self) -> str:
        return self.code

    def save(self, *args, **kwargs) -> None:
        if self.pk:
            stored = Skill.objects.filter(pk=self.pk).values_list("code", "domain").first()
            if stored is not None and stored[0] != self.code:
                raise ValidationError("Kód skillu nelze po vytvoření měnit.")
            if stored is not None and stored[1] != self.domain:
                raise ValidationError("Doménu skillu nelze po vytvoření měnit.")
        super().save(*args, **kwargs)

    def clean(self) -> None:
        super().clean()
        from . import domains

        codes = {d.code for d in domains.configured()}
        if self.domain and self.domain not in codes:
            raise ValidationError({"domain": "Doména není v tomto nasazení nakonfigurovaná (MCP_DOMAINS)."})
        if not self.domain and len(codes) > 1:
            raise ValidationError({"domain": "Při více doménách je doména skillu povinná."})

    def delete(self, *args, **kwargs):
        if self.versions.filter(status=SkillVersion.Status.PUBLISHED).exists():
            raise ValidationError("Skill s publikovanou verzí nelze smazat; vypněte ho.")
        return super().delete(*args, **kwargs)


class SkillVersionQuerySet(models.QuerySet):
    """Hromadné úpravy a mazání nesmí obejít neměnnost publikovaných verzí."""

    def _guard(self) -> None:
        if self.filter(status=SkillVersion.Status.PUBLISHED).exists():
            raise ValidationError("Publikovanou verzi skillu nelze měnit ani smazat.")

    def update(self, **kwargs):
        self._guard()
        return super().update(**kwargs)

    def delete(self):
        self._guard()
        return super().delete()


class SkillVersion(models.Model):
    """Verze skillu. Koncept lze upravovat; publikovaná verze je neměnná.

    Hranice ochrany neměnnosti publikované verze:

    * chráněno: ``save()`` a ``delete()`` instance, ``QuerySet.update()``,
      ``bulk_update()`` a ``QuerySet.delete()`` verzí, smazání skillu
      s publikovanou verzí (instance i QuerySet), Django admin (náhled jen
      pro čtení, bez mazání);
    * nechráněno: přímé SQL a jiný přístup k databázi mimo Django ORM,
      databázové migrace a ``_raw_delete``; ochrana je v aplikaci, ne
      v databázi (bez triggeru). Proti tomu chrání jen řízení přístupu
      k databázi a audit změn.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Koncept"
        PUBLISHED = "published", "Publikovaná"

    IMMUTABLE_FIELDS = (
        "skill_id", "number", "status", "title", "description", "content",
        "roles", "for_all_users", "published_at", "published_by_id",
    )

    skill = models.ForeignKey(
        Skill, verbose_name="skill", on_delete=models.CASCADE, related_name="versions"
    )
    number = models.PositiveIntegerField("číslo verze")
    status = models.CharField(
        "stav", max_length=16, choices=Status.choices, default=Status.DRAFT, editable=False
    )
    title = models.CharField("název", max_length=200)
    description = models.TextField("popis", max_length=MAX_SKILL_DESCRIPTION, blank=True)
    content = models.TextField("obsah (text promptu)")
    roles = models.JSONField(
        "role",
        default=list,
        blank=True,
        help_text="Role, kterým je skill dostupný. Role se odvozují z existujících dat.",
    )
    for_all_users = models.BooleanField(
        "pro všechny přihlášené",
        default=False,
        help_text="Dostupné všem přihlášeným uživatelům bez ohledu na roli.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", editable=False,
    )
    published_at = models.DateTimeField("publikováno", null=True, blank=True, editable=False)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", editable=False, verbose_name="publikoval",
    )

    objects = SkillVersionQuerySet.as_manager()

    class Meta:
        verbose_name = "verze skillu"
        verbose_name_plural = "verze skillů"
        ordering = ["skill__code", "-number"]
        constraints = [
            models.UniqueConstraint(fields=["skill", "number"], name="olaf_mcp_skill_version_number")
        ]
        permissions = [
            ("publish_skillversion", "Může schvalovat, publikovat a vracet verze skillů"),
        ]

    def __str__(self) -> str:
        return f"{self.skill.code} v{self.number}"

    def save(self, *args, **kwargs) -> None:
        if self.pk:
            stored = SkillVersion.objects.filter(pk=self.pk).values(*self.IMMUTABLE_FIELDS).first()
            if stored and stored["status"] == self.Status.PUBLISHED:
                current = {f: getattr(self, f) for f in self.IMMUTABLE_FIELDS}
                if current != stored:
                    raise ValidationError("Publikovanou verzi skillu nelze měnit.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status == self.Status.PUBLISHED:
            raise ValidationError("Publikovanou verzi skillu nelze smazat.")
        return super().delete(*args, **kwargs)

    def fingerprint(self) -> str:
        """Otisk obsahu, který schvalovatel viděl; publikace ho musí potvrdit."""
        payload = json.dumps(
            [self.title, self.description, self.content, sorted(self.roles or []),
             self.for_all_users],
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @property
    def is_published(self) -> bool:
        return self.status == self.Status.PUBLISHED

    def clean(self) -> None:
        from . import domains
        from .roles import known_role_codes

        errors = {}
        if len(self.content.encode("utf-8")) > MAX_SKILL_CONTENT_BYTES:
            errors["content"] = f"Obsah může mít nejvýše {MAX_SKILL_CONTENT_BYTES} bajtů."
        if not self.content.strip():
            errors["content"] = "Obsah nesmí být prázdný."
        roles = self.roles
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            errors["roles"] = "Role musí být seznam kódů."
        else:
            skill = self.skill if self.skill_id else None
            domain = domains.skill_domain(skill.domain) if skill is not None else None
            allowed = known_role_codes(domain) if domain else set()
            unknown = sorted(set(roles) - allowed)
            if unknown and skill is not None and domain is None:
                errors["roles"] = "Skill bez domény nelze ve společném nasazení určit rolím."
            elif unknown:
                errors["roles"] = f"Neznámé role nebo role jiné domény: {', '.join(unknown)}."
            elif len(roles) != len(set(roles)):
                errors["roles"] = "Role se nesmí opakovat."
        for name in ("title", "description", "content"):
            if FORBIDDEN_CHARS_RE.search(getattr(self, name) or ""):
                errors.setdefault(name, "Text obsahuje nepovolené řídicí nebo neviditelné znaky.")
        if errors:
            raise ValidationError(errors)


class SkillChange(models.Model):
    """Audit změn skillů. Ukládá jen akci, verzi, autora a názvy změněných polí."""

    class Action(models.TextChoices):
        SKILL_CREATED = "skill.created", "Vytvoření skillu"
        SKILL_ACTIVATED = "skill.activated", "Zapnutí skillu"
        SKILL_DEACTIVATED = "skill.deactivated", "Vypnutí skillu"
        VERSION_CREATED = "version.created", "Vytvoření konceptu"
        VERSION_UPDATED = "version.updated", "Úprava konceptu"
        VERSION_DELETED = "version.deleted", "Smazání konceptu"
        VERSION_PUBLISHED = "version.published", "Publikování verze"
        VERSION_ROLLED_BACK = "version.rolled_back", "Návrat k předchozí verzi"

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    action = models.CharField(max_length=32, choices=Action.choices)
    # Textově, aby záznam přežil i smazání konceptu.
    skill_code = models.CharField(max_length=64, db_index=True)
    version_number = models.PositiveIntegerField(null=True, blank=True)
    previous_version_number = models.PositiveIntegerField(null=True, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+",
    )
    detail = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name = "změna skillu"
        verbose_name_plural = "audit změn skillů"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.action} {self.skill_code}"


# --- potvrzení citlivých zápisů (E1e) -----------------------------------------
class McpConfirmation(models.Model):
    """Jednorázové, časově omezené potvrzení zápisové operace.

    Vázané na uživatele, klienta, nástroj, přesné argumenty a stav objektu
    v okamžiku náhledu. Provést ho lze až poté, co ho uživatel schválí
    v přihlášeném rozhraní OLAF (``approved_at``). Ukládá se jen hash kódu.
    """

    token_hash = models.CharField(max_length=64, unique=True)
    # Identifikátor stránky se schválením (není tajný; chrání ho přihlášení).
    public_id = models.CharField(max_length=32, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    client_id = models.CharField(max_length=100)
    client_name = models.CharField(max_length=255, blank=True)
    tool = models.CharField(max_length=64)
    title = models.CharField(max_length=200)
    arguments_hash = models.CharField(max_length=64)
    state_hash = models.CharField(max_length=64)
    preview = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"potvrzení {self.tool} ({'použité' if self.used_at else 'aktivní'})"
