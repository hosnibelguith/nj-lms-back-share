"""
Django settings for LendStack project.
Configured for local development + Heroku deployment.
"""

import json
import os
from pathlib import Path
from datetime import timedelta

import dj_database_url
from dotenv import load_dotenv

load_dotenv()

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------
def env_list(var_name, default=""):
    value = os.environ.get(var_name, default)
    return [item.strip() for item in value.split(",") if item.strip()]


def env_json(var_name, default=None):
    raw = os.environ.get(var_name)
    if not raw:
        return default if default is not None else {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{var_name} must be valid JSON.") from exc


# -------------------------------------------------------------------
# Core settings
# -------------------------------------------------------------------
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-secret-key-change-me")
DEBUG = os.environ.get("DJANGO_DEBUG", "True").lower() == "true"

ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS",
    "localhost,127.0.0.1,.herokuapp.com"
)

if not DEBUG and SECRET_KEY == "dev-secret-key-change-me":
    raise ValueError("DJANGO_SECRET_KEY must be set in production.")


# -------------------------------------------------------------------
# Security / proxy
# -------------------------------------------------------------------
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
else:
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False


# -------------------------------------------------------------------
# Application definition
# -------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Third party apps
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "django_celery_beat",
    "django_celery_results",

    # Local apps
    "accounts",
    "banking",
    "loans",
    "contracts",
    "communications",
    "activity",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "config.tenant_middleware.TenantDatabaseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Optional, isolated owner-only payment processor plugin.
PAYMENT_PROCESSOR_INSTALLED = os.environ.get('PAYMENT_PROCESSOR_INSTALLED', 'True').lower() == 'true'
PAYMENT_PROCESSOR_ALLOW_WRITES = os.environ.get('PAYMENT_PROCESSOR_ALLOW_WRITES', 'False').lower() == 'true'
if PAYMENT_PROCESSOR_INSTALLED:
    INSTALLED_APPS += ['payment_processor.apps.PaymentProcessorConfig']

# The database switch controls Mohawk reject delivery and dashboard polling.
INSTALLED_APPS += ['icollector.apps.ICollectorConfig']
ICOLLECTOR_BASE_URL = os.environ.get('ICOLLECTOR_BASE_URL', '').rstrip('/')
ICOLLECTOR_API_KEY = os.environ.get('ICOLLECTOR_API_KEY', '')
ICOLLECTOR_HMAC_SECRET = os.environ.get('ICOLLECTOR_HMAC_SECRET', '')
ICOLLECTOR_PROXY_URL = os.environ.get('ICOLLECTOR_PROXY_URL', os.environ.get('FIXIE_URL', ''))

# -------------------------------------------------------------------
# Database
# Local: SQLite
# Production/Heroku: PostgreSQL via DATABASE_URL
# -------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

if "DATABASE_URL" in os.environ:
    DATABASES["default"] = dj_database_url.config(
        conn_max_age=600,
        conn_health_checks=True,
        ssl_require=not DEBUG,
    )

TENANT_DEFAULT_DATABASE_ALIAS = os.environ.get("TENANT_DEFAULT_DATABASE_ALIAS", "default")
TENANT_DATABASES = env_json("TENANT_DATABASES", {})

for alias, database_url in TENANT_DATABASES.items():
    if alias == "default":
        raise ValueError("TENANT_DATABASES should not redefine the default database.")
    DATABASES[alias] = dj_database_url.parse(
        database_url,
        conn_max_age=600,
        conn_health_checks=True,
        ssl_require=not DEBUG,
    )

for database_config in DATABASES.values():
    database_config.setdefault("ATOMIC_REQUESTS", True)

TENANT_DATABASE_ALIASES = set(DATABASES.keys())
if TENANT_DEFAULT_DATABASE_ALIAS not in TENANT_DATABASE_ALIASES:
    raise ValueError("TENANT_DEFAULT_DATABASE_ALIAS must be a configured database alias.")

TENANT_DATABASE_DOMAINS = env_json("TENANT_DATABASE_DOMAINS", {})
TENANT_DATABASE_DOMAIN_MAP = {}
for alias, domains in TENANT_DATABASE_DOMAINS.items():
    if alias not in TENANT_DATABASE_ALIASES:
        raise ValueError(f"TENANT_DATABASE_DOMAINS references unknown database alias '{alias}'.")
    if isinstance(domains, str):
        domains = [domains]
    for domain in domains:
        TENANT_DATABASE_DOMAIN_MAP[domain.lower()] = alias

TENANT_DEBUG_HEADER_ENABLED = os.environ.get(
    "TENANT_DEBUG_HEADER_ENABLED",
    "False",
).lower() == "true"
TENANT_DATABASE_APPS = set(env_list(
    "TENANT_DATABASE_APPS",
    ",".join([
        "accounts",
        "activity",
        "admin",
        "auth",
        "banking",
        "communications",
        "contenttypes",
        "contracts",
        "loans",
        "sessions",
        "token_blacklist",
    ]),
))
DATABASE_ROUTERS = ["config.db_router.TenantDatabaseRouter"]


# -------------------------------------------------------------------
# Custom user model
# -------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"


# -------------------------------------------------------------------
# Password validation
# -------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# -------------------------------------------------------------------
# Internationalization
# -------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/Toronto"
USE_I18N = True
USE_TZ = True


# -------------------------------------------------------------------
# Static files
# -------------------------------------------------------------------
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").exists() else []

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}


# -------------------------------------------------------------------
# Media files
# -------------------------------------------------------------------
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"


# -------------------------------------------------------------------
# Default primary key field type
# -------------------------------------------------------------------
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# -------------------------------------------------------------------
# Django REST Framework
# -------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "accounts.authentication.CookieJWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "50000/day" if DEBUG else "50000/hour",
        "user": "50000/day" if DEBUG else "50000/hour",
    },
}


# -------------------------------------------------------------------
# JWT Settings
# -------------------------------------------------------------------
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=1),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}


# -------------------------------------------------------------------
# CORS / CSRF
# -------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS",
    ",".join([
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://app.mohawkloans.com",
        "https://mohawkloans.com",
        "https://www.mohawkloans.com",
        "https://frontend-ui-redisgn-3d3799602f44.herokuapp.com",
    ])
)
CORS_ALLOW_CREDENTIALS = True

CSRF_TRUSTED_ORIGINS = env_list(
    "CSRF_TRUSTED_ORIGINS",
    ",".join([
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://app.mohawkloans.com",
        "https://mohawkloans.com",
        "https://www.mohawkloans.com",
        "https://frontend-ui-redisgn-3d3799602f44.herokuapp.com",
    ])
)


# -------------------------------------------------------------------
# Celery
# -------------------------------------------------------------------
CELERY_BROKER_URL = os.environ.get(
    "REDIS_URL",
    os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
)
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "django-db")

if CELERY_BROKER_URL and CELERY_BROKER_URL.startswith("rediss://") and "ssl_cert_reqs=" not in CELERY_BROKER_URL:
    CELERY_BROKER_URL += "?ssl_cert_reqs=none"

CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"

CELERY_TASK_ALWAYS_EAGER = os.environ.get("CELERY_TASK_ALWAYS_EAGER", "False").lower() == "true"
CELERY_TASK_EAGER_PROPAGATES = CELERY_TASK_ALWAYS_EAGER
# Where tasks run inside the request, save a bank connection before its slow Flinks pull.
FLINKS_CONNECT_IN_BACKGROUND = os.environ.get("FLINKS_CONNECT_IN_BACKGROUND", "False").lower() == "true"

LOAN_WORKFLOW_REMINDERS_ENABLED = os.environ.get(
    "LOAN_WORKFLOW_REMINDERS_ENABLED",
    "True",
).lower() == "true"
LOAN_WORKFLOW_REMINDER_MAX_DAYS = int(os.environ.get("LOAN_WORKFLOW_REMINDER_MAX_DAYS", "3"))
LOAN_WORKFLOW_REMINDER_TIMEZONE = os.environ.get(
    "LOAN_WORKFLOW_REMINDER_TIMEZONE",
    "America/New_York",
)


# -------------------------------------------------------------------
# Email
# -------------------------------------------------------------------
# -------------------------------------------------------------------
# Email / SMTP
# -------------------------------------------------------------------
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True").lower() == "true"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "False").lower() == "true"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "noreply@lendstack.com")
INBOUND_EMAIL_PROVIDER = os.environ.get("INBOUND_EMAIL_PROVIDER", "graph")
INBOUND_EMAIL_HOST = os.environ.get("INBOUND_EMAIL_HOST", "outlook.office365.com")
INBOUND_EMAIL_PORT = int(os.environ.get("INBOUND_EMAIL_PORT", "993"))
INBOUND_EMAIL_USER = os.environ.get("INBOUND_EMAIL_USER", EMAIL_HOST_USER)
INBOUND_EMAIL_PASSWORD = os.environ.get("INBOUND_EMAIL_PASSWORD", EMAIL_HOST_PASSWORD)
INBOUND_EMAIL_MAILBOX = os.environ.get("INBOUND_EMAIL_MAILBOX", "INBOX")
INBOUND_EMAIL_POLL_ENABLED = os.environ.get("INBOUND_EMAIL_POLL_ENABLED", "False").lower() == "true"
INBOUND_EMAIL_POLL_LIMIT = int(os.environ.get("INBOUND_EMAIL_POLL_LIMIT", "50"))
GRAPH_TENANT_ID = os.environ.get("GRAPH_TENANT_ID", "")
GRAPH_CLIENT_ID = os.environ.get("GRAPH_CLIENT_ID", "")
GRAPH_CLIENT_SECRET = os.environ.get("GRAPH_CLIENT_SECRET", "")
GRAPH_MAILBOX = os.environ.get("GRAPH_MAILBOX", INBOUND_EMAIL_USER)
# -------------------------------------------------------------------
# Twilio
# -------------------------------------------------------------------
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
# Sender for verification codes.
TWILIO_PHONE_NUMBER = os.environ.get("TWILIO_PHONE_NUMBER", "")
# Conversational sender for staff SMS and customer replies. Falls back to
# TWILIO_PHONE_NUMBER when blank.
TWILIO_MESSAGING_PHONE_NUMBER = os.environ.get("TWILIO_MESSAGING_PHONE_NUMBER", "")
# Optional: a Messaging Service takes precedence over the single sending number.
TWILIO_MESSAGING_SERVICE_SID = os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "")
# Optional: per-message delivery receipt URL when it is not set on the number.
TWILIO_STATUS_CALLBACK_URL = os.environ.get("TWILIO_STATUS_CALLBACK_URL", "")
DEV_OTP_CODE = os.environ.get("DEV_OTP_CODE", "")


# -------------------------------------------------------------------
# Flinks
# -------------------------------------------------------------------
FLINKS_IFRAME_URL = os.environ.get(
    "FLINKS_IFRAME_URL",
    "https://alphaloans-ca-iframe.private.fin.ag/v2/?demo=false&tag=Mohawk",
)
FLINKS_INSTANCE = os.environ.get("FLINKS_INSTANCE", "alphaloans-ca")
FLINKS_CUSTOMER_ID = os.environ.get("FLINKS_CUSTOMER_ID", "855a21f3-976d-430f-9162-f5d2254b0bad")
FLINKS_SECRET_KEY_CA = os.environ.get("FLINKS_SECRET_KEY_CA", "")
MOHAWK_BANKING_ANALYSIS_API_KEY = os.environ.get("MOHAWK_BANKING_ANALYSIS_API_KEY", "")


# -------------------------------------------------------------------
# ZūmRails
# -------------------------------------------------------------------
ZUMRAILS_API_BASE_URL = os.environ.get("ZUMRAILS_API_BASE_URL", "")
ZUMRAILS_USERNAME = os.environ.get("ZUMRAILS_USERNAME", "")
ZUMRAILS_PASSWORD = os.environ.get("ZUMRAILS_PASSWORD", "")
# Optional: leave blank to discover the account's CAD wallet through the API.
ZUMRAILS_WALLET_ID = os.environ.get("ZUMRAILS_WALLET_ID", "")
# Optional alternative to wallet for EFT destination/source (AccountsReceivable / Payable).
ZUMRAILS_FUNDING_SOURCE_ID = os.environ.get("ZUMRAILS_FUNDING_SOURCE_ID", "")
ZUMRAILS_WEBHOOK_SECRET = os.environ.get("ZUMRAILS_WEBHOOK_SECRET", "")
ZUMRAILS_DRY_RUN = os.environ.get("ZUMRAILS_DRY_RUN", "True" if DEBUG else "False").lower() == "true"
# Interac AP: required when recipient email is not enrolled for AutoDeposit.
# One shared company Q&A for all customers (override via env / API Integrations).
ZUMRAILS_INTERAC_SECURITY_QUESTION = os.environ.get(
    "ZUMRAILS_INTERAC_SECURITY_QUESTION",
    "Mohawk",
)
# 3-25 letters/digits, no spaces (Zum constraint).
ZUMRAILS_INTERAC_SECURITY_ANSWER = os.environ.get(
    "ZUMRAILS_INTERAC_SECURITY_ANSWER",
    "Loans",
)


# -------------------------------------------------------------------
# AWS S3
# -------------------------------------------------------------------
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME", "lendstack-files")
AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME", "ca-central-1")

# Private Backblaze B2 storage for customer documents. Static assets continue
# to use WhiteNoise; only Django's default/media storage changes when enabled.
B2_STORAGE_ENABLED = os.environ.get("B2_STORAGE_ENABLED", "").lower() == "true"
if B2_STORAGE_ENABLED:
    B2_APPLICATION_KEY_ID = os.environ.get("B2_APPLICATION_KEY_ID", "")
    B2_APPLICATION_KEY = os.environ.get("B2_APPLICATION_KEY", "")
    B2_BUCKET_NAME = os.environ.get("B2_BUCKET_NAME", "")
    B2_ENDPOINT_URL = os.environ.get("B2_ENDPOINT_URL", "")
    B2_REGION_NAME = os.environ.get("B2_REGION_NAME", "")
    if not all(
        (
            B2_APPLICATION_KEY_ID,
            B2_APPLICATION_KEY,
            B2_BUCKET_NAME,
            B2_ENDPOINT_URL,
            B2_REGION_NAME,
        )
    ):
        raise RuntimeError("Backblaze B2 storage is enabled but incomplete.")
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "access_key": B2_APPLICATION_KEY_ID,
            "secret_key": B2_APPLICATION_KEY,
            "bucket_name": B2_BUCKET_NAME,
            "endpoint_url": B2_ENDPOINT_URL,
            "region_name": B2_REGION_NAME,
            "signature_version": "s3v4",
            "addressing_style": "path",
            "default_acl": None,
            "querystring_auth": True,
            "querystring_expire": 300,
            "file_overwrite": False,
            "object_parameters": {"ServerSideEncryption": "AES256"},
        },
    }


ARRIVE_ENABLED = os.environ.get("ARRIVE_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
ARRIVE_API_KEY = os.environ.get("ARRIVE_API_KEY", "")
ARRIVE_WEBHOOK_URL = os.environ.get(
    "ARRIVE_WEBHOOK_URL",
    "https://app.arrivecard.ca/api/webhooks/lendstack/decision/",
)
# Sent separately from the decision: final authorization for Arrive to move
# money from the lender wallet onto the customer's card.
ARRIVE_FUNDING_WEBHOOK_URL = os.environ.get(
    "ARRIVE_FUNDING_WEBHOOK_URL",
    "https://app.arrivecard.ca/api/webhooks/lendstack/funding/",
)
ARRIVE_WEBHOOK_SECRET = os.environ.get("ARRIVE_WEBHOOK_SECRET", "")
ARRIVE_PORTAL_BASE_URL = os.environ.get(
    "ARRIVE_PORTAL_BASE_URL",
    os.environ.get("FRONTEND_URL", "http://localhost:3000"),
)
ARRIVE_FRAME_ANCESTORS = env_list(
    "ARRIVE_FRAME_ANCESTORS",
    "https://app.arrivecard.ca",
)
ARRIVE_HANDOFF_TOKEN_TTL_SECONDS = int(os.environ.get("ARRIVE_HANDOFF_TOKEN_TTL_SECONDS", "1800"))


# -------------------------------------------------------------------
# Frontend URL
# -------------------------------------------------------------------
FRONTEND_URL = os.environ.get(
    "FRONTEND_URL",
    "http://localhost:3000" if DEBUG else "https://app.mohawkloans.com",
)

# Lender-facing brand used in UI copy, customer communications, and the IBV iframe.
LENDER_BRAND_NAME = os.environ.get("LENDER_BRAND_NAME", "MohawkLoans")


# -------------------------------------------------------------------
# Logging
# -------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {
            "format": "[{asctime}] {levelname} {message}",
            "style": "{",
            "datefmt": "%H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        "django.server": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "celery": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "banking": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "loans": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}


# -------------------------------------------------------------------
# Cookie auth settings
# -------------------------------------------------------------------
AUTH_COOKIE_ACCESS = "access_token"
AUTH_COOKIE_REFRESH = "refresh_token"

AUTH_COOKIE_HTTP_ONLY = True
if DEBUG:
    AUTH_COOKIE_SECURE = False
    AUTH_COOKIE_SAMESITE = "Lax"
else:
    AUTH_COOKIE_SECURE = True
    AUTH_COOKIE_SAMESITE = "None"
AUTH_COOKIE_ACCESS_PATH = "/"
AUTH_COOKIE_REFRESH_PATH = "/"
AUTH_COOKIE_MAX_AGE_ACCESS = 60 * 60            # 1 hour
AUTH_COOKIE_MAX_AGE_REFRESH = 60 * 60 * 24 * 7  # 7 days
CSRF_COOKIE_NAME = "csrftoken"
CSRF_COOKIE_PATH = "/"
CSRF_COOKIE_HTTPONLY = False

if DEBUG:
    CSRF_COOKIE_SAMESITE = "Lax"
else:
    CSRF_COOKIE_SAMESITE = "None"
