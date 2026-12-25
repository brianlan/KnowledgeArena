import os
import secrets
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("ARENA_DATA", BASE_DIR / ".data"))
DATA.mkdir(parents=True, exist_ok=True)


def persistent_key():
    path = DATA / "secret.key"
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=DATA, delete=False) as tmp:
            tmp.write(secrets.token_urlsafe(64).encode())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp.name)
    return path.read_text().strip()


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or persistent_key()
DEBUG = False
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",")
CSRF_TRUSTED_ORIGINS = [
    v for v in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if v
]
SECURE_PROXY_SSL_HEADER = (
    ("HTTP_X_FORWARDED_PROTO", "https")
    if os.environ.get("TRUST_HTTPS_PROXY") == "1"
    else None
)
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = os.environ.get("HTTPS_ONLY") == "1"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
ROOT_URLCONF = "arena.urls"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "arena",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA / "arena.sqlite3",
        "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
    }
}
STATIC_URL = "/static/"
WHITENOISE_USE_FINDERS = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = os.environ.get("ARENA_TIME_ZONE", "Asia/Shanghai")
FILE_UPLOAD_MAX_MEMORY_SIZE = 9 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 9 * 1024 * 1024
QUICK_SECONDS = float(os.environ.get("QUICK_SECONDS", "10"))
EXTRA_BLANK_SECONDS = float(os.environ.get("EXTRA_BLANK_SECONDS", "5"))
OPEN_QA_QUICK_SECONDS = float(os.environ.get("OPEN_QA_QUICK_SECONDS", "15"))
