"""
Django settings for the OLAF backend.

Single-file settings for V1; split into base/local/prod once we have a real
production deploy.
"""
import os
import sys
from pathlib import Path

import dj_database_url
import environ
from django.core.exceptions import ImproperlyConfigured

TESTING = "test" in sys.argv

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY", default="insecure-dev-key-do-not-use-in-production")
DEBUG = env.bool("DJANGO_DEBUG", default=True)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

# Argon2 first — passwords are hashed with Argon2id (see PRD §7 Security & Privacy).
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third-party
    "rest_framework",
    "corsheaders",
    "django_celery_beat",
    "django_celery_results",
    # olaf_mcp před oauth2_provider, aby jeho šablony (souhlas v češtině)
    # měly přednost před šablonami knihovny.
    "olaf_mcp",
    "oauth2_provider",
    # olaf
    "accounts",
    "workspaces",
    "events",
    "communities",
    "discussions",
    "gear",
    "notifications",
    "audit",
    "contracts",
    "races",
    "personal_calendar",
]

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # MCP/OAuth endpointy existují jen při MCP_ENABLED=True, jinak 404.
    "olaf_mcp.gate.McpGateMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "workspaces.middleware.TenantResolverMiddleware",
    "olaf.session_debug.SessionDebugMiddleware",
    "olaf.no_store_middleware.NoStoreApiMiddleware",
]

ROOT_URLCONF = "olaf.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "olaf.wsgi.application"
ASGI_APPLICATION = "olaf.asgi.application"

DATABASES = {
    "default": dj_database_url.config(
        default=env("DATABASE_URL", default="postgres://olaf:olaf@postgres:5432/olaf"),
        conn_max_age=600,
        conn_health_checks=True,
    )
}

# Sessions: HTTP-only secure cookies, SameSite=Lax, 30-day rolling expiry (PRD §5.1).
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30
SESSION_SAVE_EVERY_REQUEST = True
# CSRF cookie must be readable by JS so the SPA can echo it in X-CSRFToken header.
# The session cookie (HTTP-only) is what protects against XSS stealing the session.
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = not DEBUG

# Cookie domain — set to the parent domain (`.olaf.events`) in production so
# the frontend on `olaf.events` can read the csrftoken set by `api.olaf.events`
# via document.cookie. Without this both cookies are host-only and the SPA
# can't see them across the subdomain split. Empty/None = Django default
# (host-only) — used locally where everything talks to localhost.
_cookie_domain = env("COOKIE_DOMAIN", default="")
if _cookie_domain:
    CSRF_COOKIE_DOMAIN = _cookie_domain
    SESSION_COOKIE_DOMAIN = _cookie_domain

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

# Private participant files — kept apart from public media.
PRIVATE_MEDIA_ROOT = env("PRIVATE_MEDIA_ROOT", default=str(BASE_DIR / "private_media"))
PRIVATE_MEDIA_URL = "/private-media/"
STORAGES["private"] = {
    "BACKEND": "django.core.files.storage.FileSystemStorage",
    "OPTIONS": {"location": PRIVATE_MEDIA_ROOT, "base_url": PRIVATE_MEDIA_URL},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# CORS — allow the Next.js dev server only in DEBUG.
CORS_ALLOWED_ORIGINS = (
    ["http://localhost:3000"] if DEBUG else env.list("CORS_ALLOWED_ORIGINS", default=[])
)
CORS_ALLOW_CREDENTIALS = True

# CSRF — Django's CsrfViewMiddleware checks the Origin header against this list
# for cross-origin POST/DELETE etc. DRF's SessionAuthentication only enforces CSRF
# for authenticated requests, so anon signups slip through without this setting,
# but authenticated logout / write endpoints hit it.
CSRF_TRUSTED_ORIGINS = env.list(
    "CSRF_TRUSTED_ORIGINS",
    default=["http://localhost:3000"] if DEBUG else [],
)

# Email — MailHog locally, ACS Email in production.
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env("EMAIL_HOST", default="mailhog")
EMAIL_PORT = env.int("EMAIL_PORT", default=1025)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=False)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="no-reply@olaf.events")

# Recipients pro race sync agent alerts (chyba / spike ve flagged /
# velký update batch). Prázdný list = notifikace vypnuté (default).
# Konfigurace: env var `RACE_SYNC_NOTIFY_EMAILS=a@b.cz,c@d.cz`.
RACE_SYNC_NOTIFY_EMAILS = env.list("RACE_SYNC_NOTIFY_EMAILS", default=[])

# Shared-secret token pro externí trigger daily race sync (POST
# /api/races/sync-trigger/). V prod ho má GitHub Actions scheduled
# workflow. Prázdná hodnota = endpoint zavřený (503).
RACES_SYNC_TOKEN = env("RACES_SYNC_TOKEN", default="")

# System-level Anthropic API key pro auto-extract z race URL („Chybí
# tu závod?" flow). User nemusí mít vlastní key. Prázdný = extract
# feature vypnutá, endpoint vrátí 503.
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")
ANTHROPIC_INGEST_MODEL = env(
    "ANTHROPIC_INGEST_MODEL", default="claude-haiku-4-5"
)

# Celery — Redis broker; results disabled by default to avoid double-storing.
CELERY_BROKER_URL = env("REDIS_URL", default="redis://redis:6379/0")
CELERY_RESULT_BACKEND = "django-db"
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True
# In tests, run tasks synchronously so mail.outbox + DB assertions just work.
if TESTING:
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "olaf.authentication.SessionAuthenticationWith401",
        # Bearer-token auth for external clients (mountain-guide skill,
        # CLI scripts, CI). Tokens are issued from /settings/integrations/
        # and stored in accounts.APIToken. Session auth wins when both are
        # present (cookie precedence is fine — the browser flow is the
        # common case).
        "olaf.authentication.APITokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_THROTTLE_RATES": {
        "register": "5/h",
        "login": "5/15m",
        "password_reset": "5/h",
        "resend_verification": "5/h",
        "workspace_contact": "5/h",
        "user_search": "60/min",
    },
}

# Frontend base URL — embedded in email links (verification, password reset).
FRONTEND_URL = env("FRONTEND_URL", default="http://localhost:3000")

# Public-facing API URL — použité pro absolutní odkazy z e-mailů, které
# míří na API (např. `/api/events/e/<public_id>.ics` download link
# v potvrzovacím mailu). V prodě = `https://api.olaf.events`, v dev
# fallback = `http://localhost:8000`.
API_PUBLIC_URL = env("API_PUBLIC_URL", default="http://localhost:8000")

# --- MCP server + OAuth 2.1 authorization server (etapa MCP-E1a) ---
# Ve výchozím stavu vypnuto: všechny MCP a OAuth adresy vrací 404.
MCP_ENABLED = env.bool("MCP_ENABLED", default=False)
# Kanonická adresa chráněného zdroje (RFC 8707/9728). Tokeny musí být
# vydané právě pro ni, jinak je /mcp odmítne.
MCP_RESOURCE_URL = f"{API_PUBLIC_URL.rstrip('/')}/mcp"
# Povolené hodnoty hlavičky Origin (ochrana proti DNS rebinding). Prázdné =
# požadavky s hlavičkou Origin se odmítají; MCP klienti ji běžně neposílají.
MCP_ALLOWED_ORIGINS = env.list("MCP_ALLOWED_ORIGINS", default=[])
# Sdílené limity (přes databázi, napříč procesy): registrace klientů na
# IP a hodinu + globální strop, žádosti o token na IP a minutu, volání /mcp
# na uživatele a klienta za minutu.
MCP_DCR_RATE_PER_HOUR = env.int("MCP_DCR_RATE_PER_HOUR", default=10)
MCP_DCR_GLOBAL_PER_HOUR = env.int("MCP_DCR_GLOBAL_PER_HOUR", default=100)
MCP_TOKEN_RATE_PER_MINUTE = env.int("MCP_TOKEN_RATE_PER_MINUTE", default=30)
MCP_CALL_RATE_PER_MINUTE = env.int("MCP_CALL_RATE_PER_MINUTE", default=120)
# Odmítnuté Bearer tokeny na /mcp na IP a minutu (pak 429).
MCP_AUTH_FAILURE_RATE_PER_MINUTE = env.int("MCP_AUTH_FAILURE_RATE_PER_MINUTE", default=30)
# Počet důvěryhodných proxy před aplikací (X-Forwarded-For). 0 = REMOTE_ADDR.
# Pro produkci nutno nastavit podle skutečné infrastruktury.
MCP_TRUSTED_PROXY_HOPS = env.int("MCP_TRUSTED_PROXY_HOPS", default=0)
# Úklid (olaf_mcp.cleanup): klient bez tokenu po registraci, nečinný klient,
# doba uchování auditu.
MCP_UNUSED_CLIENT_GRACE_HOURS = env.int("MCP_UNUSED_CLIENT_GRACE_HOURS", default=24)
MCP_IDLE_CLIENT_DAYS = env.int("MCP_IDLE_CLIENT_DAYS", default=90)
MCP_AUDIT_RETENTION_DAYS = env.int("MCP_AUDIT_RETENTION_DAYS", default=365)

# Výchozí model knihovny, uvedený výslovně: Django ho potřebuje pro migraci
# s vazbou na swappable model (olaf_mcp.McpClient).
OAUTH2_PROVIDER_APPLICATION_MODEL = "oauth2_provider.Application"

# Domény obsluhované MCP serverem (olaf_mcp.domains); první je hlavní.
MCP_DOMAINS = [code.strip() for code in env.list("MCP_DOMAINS", default=["events"])]
# Zapnuté MCP vyžaduje výslovně nastavené MCP_DOMAINS: výchozí hodnota slouží
# jen vypnutému serveru a testům, aby nasazení nevystavilo cizí doménu.
if MCP_ENABLED and not os.environ.get("MCP_DOMAINS", "").strip():
    raise ImproperlyConfigured("MCP_ENABLED vyžaduje výslovně nastavené MCP_DOMAINS.")

from olaf_mcp.domains import oauth_settings as _mcp_oauth_settings

OAUTH2_PROVIDER = {
    # Scope a výchozí scope z popisu domén (dnes events:read, events:write).
    **_mcp_oauth_settings(MCP_DOMAINS),
    "OAUTH2_VALIDATOR_CLASS": "olaf_mcp.oauth.McpOAuth2Validator",
    # Autorizační kód 60 s, access token 1 h, refresh token 30 dní s rotací
    # a detekcí opakovaného použití (zneplatní celou rodinu tokenů).
    "AUTHORIZATION_CODE_EXPIRE_SECONDS": 60,
    "ACCESS_TOKEN_EXPIRE_SECONDS": 60 * 60,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 60 * 60 * 24 * 30,
    "ROTATE_REFRESH_TOKEN": True,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    "REFRESH_TOKEN_GRACE_PERIOD_SECONDS": 0,
    "REQUEST_APPROVAL_PROMPT": "force",
    "PKCE_REQUIRED": True,
    # http jen pro loopback (RFC 8252) - vynucuje olaf_mcp.oauth.
    "ALLOWED_REDIRECT_URI_SCHEMES": ["https", "http"],
    "ALLOW_URI_WILDCARDS": False,
    "ALLOW_LOCALHOST_LOOPBACK": False,
    "OIDC_ENABLED": False,
    "OIDC_ISS_ENDPOINT": API_PUBLIC_URL.rstrip("/"),
    # RFC 9700: S256, tokeny v DB jen jako otisk, žádný implicit/password grant.
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT": True,
    "COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS": True,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
    "COMPLIANT_BCP_RFC9700_REFRESH_TOKEN": True,
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_SCHEME": True,
    "COMPLIANT_BCP_RFC9700_REDIRECT_URI_MATCHING": True,
    "COMPLIANT_BCP_RFC9700_PKCE_REQUIRED": True,
    # Dynamická registrace klientů (RFC 7591) - otevřená, ale omezená
    # validací metadat a limitem v olaf_mcp.oauth.
    "DCR_ENABLED": True,
    "DCR_REGISTRATION_PERMISSION_CLASSES": ("oauth2_provider.dcr.AllowAllDCRPermission",),
    # Registrační token (RFC 7592) klientovi nevydáváme, stačí minimální platnost.
    "DCR_REGISTRATION_TOKEN_EXPIRE_SECONDS": 60,
    "CIMD_ENABLED": False,
    "OAUTH2_RESPONSE_TYPES_SUPPORTED": ["code"],
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": [
        "none",
        "client_secret_basic",
        "client_secret_post",
    ],
    "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": MCP_RESOURCE_URL,
    "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [API_PUBLIC_URL.rstrip("/")],
    # Token platí jen pro MCP_RESOURCE_URL (porovnání s konfigurací, ne s
    # adresou požadavku, kterou za proxy Django vidí jako http).
    "RESOURCE_SERVER_TOKEN_RESOURCE_VALIDATOR": "olaf_mcp.oauth.validate_mcp_resource",
}

# Dev session debug — wire the SessionDebugMiddleware logger to stdout.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
    },
    "loggers": {
        "session.debug": {"handlers": ["console"], "level": "WARNING"},
    },
}

# Web Push (VAPID) — read from env. Empty values disable push entirely;
# subscribe endpoint returns 503 so the frontend can show "push není
# k dispozici" instead of failing silently.
VAPID_PUBLIC_KEY = env("VAPID_PUBLIC_KEY", default="")
VAPID_PRIVATE_KEY = env("VAPID_PRIVATE_KEY", default="")
VAPID_SUBJECT = env("VAPID_SUBJECT", default="mailto:no-reply@olaf.events")

# Integration tokens (Notion, Anthropic) are stored encrypted per-user
# via accounts.integrations.encrypt_token. The Fernet key is derived
# from DJANGO_SECRET_KEY (see that module) — no separate env var to
# manage. Consequence: rotating SECRET_KEY invalidates every stored
# integration token; users just re-enter them in /settings/integrace.
# That's acceptable since rotation should be rare and the affected
# users see a clear "připoj znovu" state.
