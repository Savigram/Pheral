"""
Django settings for Pheral.

Local development: SQLite + in-memory channel layer, plain http://localhost.
Production (Render etc.): set DATABASE_URL, REDIS_URL and DJANGO_DEBUG=False.

Put local values in a .env file next to manage.py, e.g.:
    DJANGO_DEBUG=True
    DJANGO_SECRET_KEY=something-long-and-random
"""

import os
from pathlib import Path

import cloudinary
from dotenv import load_dotenv

# ============================================================
# BASE
# ============================================================

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env", override=True)


def env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_list(name):
    return [item.strip() for item in os.environ.get(name, "").split(",") if item.strip()]


# ============================================================
# SECURITY
# ============================================================

# Safe default: OFF. Set DJANGO_DEBUG=True in your local .env.
DEBUG = env_bool("DJANGO_DEBUG", False)

_INSECURE_DEFAULT_KEY = "django-insecure-change-this-before-production"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", _INSECURE_DEFAULT_KEY)

# Login tokens (JWT), sessions and signed data are all protected by this key. With the
# public default anyone could forge them, so production refuses to start without a real one.
if not DEBUG and SECRET_KEY == _INSECURE_DEFAULT_KEY:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to a long random value when DJANGO_DEBUG is False.")

ENVIRONMENT = os.environ.get("DJANGO_ENVIRONMENT", "development")


# ============================================================
# HOSTS / CSRF
# (the WebSocket origin check also uses ALLOWED_HOSTS)
# ============================================================

ALLOWED_HOSTS = [
    "127.0.0.1",
    "localhost",
    "pheral.onrender.com",
    "pheral-o94i.onrender.com",
    ".ngrok-free.dev",
    "pheral.pxxlspace.cv",
    "pheral-1.onrender.com"
] + env_list("DJANGO_ALLOWED_HOSTS")

CSRF_TRUSTED_ORIGINS = [
    "https://pheral.onrender.com",
    "https://pheral-o94i.onrender.com",
    "https://shivering-unscrew-quaintly.ngrok-free.dev",
    "https://pheral.pxxlspace.cv",
    "https://pheral-1.onrender.com"
] + env_list("DJANGO_CSRF_TRUSTED_ORIGINS")


# ============================================================
# APPLICATIONS
# ============================================================

INSTALLED_APPS = [
    "daphne",  # must be first: makes `runserver` speak ASGI (WebSockets)

    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    "channels",
    "cloudinary",

    "pheral",
]


# ============================================================
# MIDDLEWARE
# ============================================================

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]


# Browser testing of the Flutter app (flutter run -d edge). A native phone app never needs CORS, so this
# is DEBUG-only and production is unaffected. Needs:  pip install django-cors-headers
if DEBUG:
    try:
        from corsheaders.defaults import default_headers
    except ImportError:
        import warnings
        warnings.warn("django-cors-headers is not installed: the app cannot call this API from a browser.")
    else:
        INSTALLED_APPS += ["corsheaders"]
        MIDDLEWARE.insert(MIDDLEWARE.index("django.middleware.common.CommonMiddleware"), "corsheaders.middleware.CorsMiddleware")
        CORS_ALLOW_ALL_ORIGINS = True
        CORS_ALLOW_HEADERS = list(default_headers) + ["idempotency-key"]


# ============================================================
# URLS / TEMPLATES
# ============================================================

ROOT_URLCONF = "config.urls"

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
                "pheral.context_processors.unread_notifications",
            ],
        },
    },
]


# ============================================================
# WSGI / ASGI / CHANNELS
# ============================================================

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

REDIS_URL = os.environ.get("REDIS_URL", "")

if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {"hosts": [REDIS_URL]},
        }
    }
else:
    # Development only: works inside ONE process. With 2+ workers/instances
    # (Render scaling, gunicorn workers) messages will not cross between them.
    CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
    }


# ============================================================
# CACHE
# Idempotency keys (double-payment protection), WebSocket tickets, rate limits, OTP
# cooldowns and FX quotes all live in the cache, so every worker must share ONE cache.
# Redis does that. The per-process fallback is fine for one worker on a dev machine only.
# ============================================================

if REDIS_URL:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    if not DEBUG:
        import warnings
        warnings.warn(
            "REDIS_URL is not set: payment retry protection, rate limits and WebSocket tickets "
            "only work with a SINGLE worker. Set REDIS_URL before running more than one.",
            RuntimeWarning,
        )


# ============================================================
# DATABASE
# ============================================================

DATABASE_URL = os.environ.get("DATABASE_URL", "")

if DATABASE_URL:
    import dj_database_url

    DATABASES = {
        "default": dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=0,           # no long-lived connections (Channels uses threads)
            conn_health_checks=True,  # drop dead connections before reuse
            ssl_require=True,
        )
    }
    DATABASES["default"].setdefault("OPTIONS", {}).update({
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    })
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }


# ============================================================
# PASSWORD VALIDATION
# ============================================================

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ============================================================
# INTERNATIONALIZATION
# ============================================================

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True


# ============================================================
# STATIC / MEDIA FILES
# ============================================================

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

# The manifest storage fails on any missing static file, which is annoying in
# development, so it is only used when DEBUG is off.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"


# ============================================================
# CLOUDINARY
# ============================================================

CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "")

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=CLOUDINARY_API_KEY,
    api_secret=CLOUDINARY_API_SECRET,
    secure=True,
)


# ============================================================
# EMAIL
# ============================================================

EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "Pheral <no-reply@pheral.app>")


# ============================================================
# FLUTTERWAVE
# ============================================================

FLW_PUBLIC_KEY = os.environ.get("FLW_PUBLIC_KEY", "")
FLW_SECRET_KEY = os.environ.get("FLW_SECRET_KEY", "")

# views.py reads FLW_WEBHOOK_HASH. FLW_SECRET_HASH is accepted as the old name,
# so your existing .env keeps working. Must equal the "secret hash" you set in
# the Flutterwave dashboard under Settings > Webhooks.
FLW_WEBHOOK_HASH = os.environ.get("FLW_WEBHOOK_HASH") or os.environ.get("FLW_SECRET_HASH", "")

# Optional static-IP proxy for calls Flutterwave requires from a whitelisted IP.
FLW_PROXY_URL = os.environ.get("FLW_PROXY_URL", "")

# SANDBOX ONLY. A suffix like "_PMCKDU_1" makes test transfers succeed. It must
# be EMPTY in production, or real transfer references get corrupted. Set it in
# your local .env only.
FLW_SANDBOX_REFERENCE_SUFFIX = os.environ.get("FLW_SANDBOX_REFERENCE_SUFFIX", "")

# ---- PHERAL FEES (all changeable on Render without a new build) ----
# Withdrawal to a bank, tiered by amount: "up_to:fee,up_to:fee,...,0:fee" (0 = no upper limit).
# Default: up to 5,000 = N30, up to 10,000 = N50, up to 50,000 = N100, above = N130.
# Free withdrawals: set WITHDRAWAL_FEE_TIERS to "0:0". A flat WITHDRAWAL_FEE above 0 overrides the tiers.
WITHDRAWAL_FEE = os.environ.get("WITHDRAWAL_FEE", "0")
WITHDRAWAL_FEE_TIERS = os.environ.get("WITHDRAWAL_FEE_TIERS", "5000:30,10000:50,50000:100,0:130")

# Add money by card or bank page: the user pays this ON TOP, the wallet gets the full amount they asked for.
# Percent of the amount, rounded up to a whole naira, never more than the cap (cap applies to NGN).
TOPUP_FEE_PERCENT = os.environ.get("TOPUP_FEE_PERCENT", "1.5")
TOPUP_FEE_CAP = os.environ.get("TOPUP_FEE_CAP", "2000")
TOPUP_FEE_MIN = os.environ.get("TOPUP_FEE_MIN", "0")

# Money sent to the user's own Pheral account number: the fee is taken out of what arrives.
DEPOSIT_FEE_PERCENT = os.environ.get("DEPOSIT_FEE_PERCENT", "0.5")
DEPOSIT_FEE_CAP = os.environ.get("DEPOSIT_FEE_CAP", "100")
DEPOSIT_FEE_MIN = os.environ.get("DEPOSIT_FEE_MIN", "0")

# Paying into a group (collections and plain contributions): the member pays this ON TOP, the group gets the
# full amount. Naira only. Set GROUP_FEE_PERCENT to 0 to make it free (for example for a launch month).
GROUP_FEE_PERCENT = os.environ.get("GROUP_FEE_PERCENT", "1")
GROUP_FEE_CAP = os.environ.get("GROUP_FEE_CAP", "200")
GROUP_FEE_MIN = os.environ.get("GROUP_FEE_MIN", "10")

# Percent of each currency conversion Pheral keeps (views.py reads this).
FX_MARGIN_PERCENT = os.environ.get("FX_MARGIN_PERCENT", "1.5")
FX_QUOTE_TTL_SECONDS = int(os.environ.get("FX_QUOTE_TTL_SECONDS", "45"))

# Live exchange rates (free API, no key). NGN -> every active currency is refreshed on demand.
FX_AUTO = env_bool("FX_AUTO", True)                       # FX_AUTO=0 turns it off (rates stay manual)
FX_API_URL = os.environ.get("FX_API_URL", "https://open.er-api.com/v6/latest/{base}")
FX_REFRESH_MINUTES = int(os.environ.get("FX_REFRESH_MINUTES", "60"))
FX_MAX_AGE_HOURS = int(os.environ.get("FX_MAX_AGE_HOURS", "48"))   # older rates pause Send abroad; 0 = never
FX_MANUAL_PAIRS = os.environ.get("FX_MANUAL_PAIRS", "")   # e.g. "NGN:GHS" to keep that rate hand-set


# ============================================================
# SESSIONS / COOKIES
# ============================================================

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG

CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = not DEBUG


# ============================================================
# SECURITY HEADERS / HTTPS
# ============================================================

SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
X_FRAME_OPTIONS = "DENY"

# Only force HTTPS outside development (plain http://localhost must keep working).
SECURE_SSL_REDIRECT = not DEBUG
SECURE_HSTS_SECONDS = 0 if DEBUG else 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG

# Render / ngrok terminate TLS and forward this header.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


# ============================================================
# PWA
# ============================================================

PWA_APP_NAME = "Pheral"
PWA_APP_SHORT_NAME = "Pheral"
PWA_APP_DESCRIPTION = "Chat, Pay and Hire."
PWA_APP_THEME_COLOR = "#6C3BFF"
PWA_APP_BACKGROUND_COLOR = "#FFFFFF"
PWA_APP_DISPLAY = "standalone"


# ============================================================
# MODELS / AUTH
# ============================================================

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "pheral.User"

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/chat/"
LOGOUT_REDIRECT_URL = "/login/"


# ============================================================
# TEMPORARY: master OTP bypass for testing before real SMS exists.
# Read from the environment so it is never committed. Leave it UNSET in
# production: anyone who knows the code can verify ANY phone number with it.
# Delete this feature once a real SMS provider is live.
# ============================================================
# Only honoured when DEBUG is on, or when you explicitly set ALLOW_MASTER_OTP=true.
MASTER_OTP_CODE = os.environ.get("MASTER_OTP_CODE", "") if (DEBUG or env_bool("ALLOW_MASTER_OTP")) else ""


# ============================================================
# LOGGING
# ============================================================

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "pheral": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
    },
}


from datetime import timedelta

INSTALLED_APPS += ["rest_framework", "rest_framework_simplejwt.token_blacklist"]   # blacklist = real logout

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework_simplejwt.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.UserRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"user": "240/min", "auth": "10/min", "money": "30/min", "sync": "6/min"},
}
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=365),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
}
FIREBASE_CREDENTIALS_JSON = os.environ.get("FIREBASE_CREDENTIALS_JSON", "")   # service-account JSON as one string


# ============================================================
# SMS (Termii) - sends the OTP codes. Without TERMII_API_KEY no code is delivered.
# "dnd" is the channel that reaches numbers on Nigeria's Do-Not-Disturb list; it needs an
# approved sender ID. "generic" works while that approval is pending (may show a random sender).
# ============================================================

TERMII_API_KEY = os.environ.get("TERMII_API_KEY", "")
TERMII_SENDER_ID = os.environ.get("TERMII_SENDER_ID", "Pheral")
TERMII_CHANNEL = os.environ.get("TERMII_CHANNEL", "dnd")
TERMII_BASE_URL = os.environ.get("TERMII_BASE_URL", "https://api.ng.termii.com")

# Money safety. DAILY_SEND_LIMIT is in naira per user per day; 0 turns it off. Set it for the beta (e.g. 20000).
DAILY_SEND_LIMIT = os.environ.get("DAILY_SEND_LIMIT", "0")
# Pocket levels, naira, "cap:daily_send:monthly_to_bank" for level 1 then level 2 (0 = no limit on that number).
# Level 1 = phone only, level 2 = BVN given. DAILY_SEND_LIMIT above (if > 0) overrides the daily number for everyone.
POCKET_LEVELS = os.environ.get("POCKET_LEVELS", "50000:20000:20000,200000:50000:100000")
# Wallets every user gets (comma separated currency codes that exist and are active in the admin).
WALLET_CURRENCIES = os.environ.get("WALLET_CURRENCIES", "NGN,USD")
# Your estimated commission on airtime/data, as a percent of the sale, recorded as revenue (0 = don't record).
BILL_COMMISSION_PERCENT = os.environ.get("BILL_COMMISSION_PERCENT", "0")

# SMS provider: "auto" (Termii for +234 numbers if configured, Twilio for the rest), "twilio" or "termii".
SMS_PROVIDER = os.environ.get("SMS_PROVIDER", "auto")
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_MESSAGING_SERVICE_SID = os.environ.get("TWILIO_MESSAGING_SERVICE_SID", "")   # preferred
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER", "")                         # used if no service SID

# Render's health check hits plain http inside the network; do not redirect it.
SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]

# Pheral Star: price of one month in naira (about one US dollar). Override with the STAR_PRICE_NGN env var.
STAR_PRICE_NGN = int(os.environ.get("STAR_PRICE_NGN", "1500"))

# Shown on the public Privacy / Terms pages. Set both on Render.
LEGAL_NAME = os.environ.get("LEGAL_NAME", "Pheral")
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "")
