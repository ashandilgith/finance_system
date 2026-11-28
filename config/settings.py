"""Settings for the PCAG payments and advances system.

ONE SWITCH: ``DEPLOYMENT=cloud`` (default) or ``DEPLOYMENT=local`` picks matching defaults for
the database, file storage and AI model. Every default can still be overridden on its own.

| Part        | cloud                                   | local (church server)                  |
|-------------|-----------------------------------------|----------------------------------------|
| Database    | DATABASE_URL (Cloud SQL PostgreSQL)     | PostgreSQL on localhost                |
| Files       | MEDIA_ROOT (Cloud Storage FUSE mount)   | /srv/pcag/media                        |
| AI          | Gemini via its OpenAI-compatible API    | llama.cpp server on http://127.0.0.1:8080/v1 |

With no DATABASE_URL at all (a laptop or the free demo) SQLite is used.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")
env = os.environ.get

DEPLOYMENT = env("DEPLOYMENT", "cloud").lower()
LOCAL = DEPLOYMENT == "local"

SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-only-insecure-key-change-me")
DEBUG = env("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = [h for h in env("DJANGO_ALLOWED_HOSTS", "*" if DEBUG else "").split(",") if h]
CSRF_TRUSTED_ORIGINS = [o for o in env("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o]
for host_var in ("RENDER_EXTERNAL_HOSTNAME", "K_SERVICE_HOST"):
    if env(host_var):
        ALLOWED_HOSTS.append(env(host_var))
        CSRF_TRUSTED_ORIGINS.append(f"https://{env(host_var)}")

INSTALLED_APPS = [
    "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "django.contrib.humanize", "payments",
]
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
ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [], "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request", "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages", "payments.context_processors.nav",
    ]},
}]
WSGI_APPLICATION = "config.wsgi.application"


def _database_from_url(url):
    from urllib.parse import unquote, urlparse
    p = urlparse(url)
    return {"ENGINE": "django.db.backends.postgresql", "NAME": p.path.lstrip("/"),
            "USER": unquote(p.username or ""), "PASSWORD": unquote(p.password or ""),
            "HOST": p.hostname or "", "PORT": str(p.port or ""), "CONN_MAX_AGE": 60}


DATABASE_URL = env("DATABASE_URL") or ("postgres://pcag:pcag@127.0.0.1:5432/pcag" if LOCAL and env("USE_POSTGRES") == "1" else "")
DATABASES = {"default": _database_from_url(DATABASE_URL) if DATABASE_URL else
             {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / "db.sqlite3"}}

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Asia/Colombo"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage" if DEBUG
                    else "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT") or ("/srv/pcag/media" if LOCAL and not DEBUG else BASE_DIR / "media"))
DATA_UPLOAD_MAX_MEMORY_SIZE = 15 * 1024 * 1024
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
CURRENCY = "LKR"

# AI: every provider is reached through the OpenAI-compatible Chat Completions API.
AI_BASE_URL = env("AI_BASE_URL") or ("http://127.0.0.1:8080/v1" if LOCAL else
                                     "https://generativelanguage.googleapis.com/v1beta/openai/")
AI_API_KEY = env("AI_API_KEY", "")
AI_MODEL = env("AI_MODEL") or ("local-model" if LOCAL else "gemini-3.1-flash-lite")
AI_ENABLED = env("AI_ENABLED", "1" if (AI_API_KEY or LOCAL) else "0") == "1"

# Email: simulated (in-app inbox) until a provider is configured.
EMAIL_PROVIDER = env("EMAIL_PROVIDER", "simulated")
SITE_URL = env("SITE_URL", "http://127.0.0.1:8000")

# Advance rules from the brief (configurable, several are still open decisions)
REMINDER_DAYS = [int(d) for d in env("REMINDER_DAYS", "7,14,21").split(",")]
