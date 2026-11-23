"""Local preview is the default; production credentials are environment-only."""
import os
import secrets
from pathlib import Path
from dotenv import load_dotenv

base_dir = Path(__file__).resolve().parent.parent
BASE_DIR = base_dir
load_dotenv(base_dir / ".env", override=False)
# This is the application entry configuration, not a reusable library. Use OS
# trust roots (including institutional CAs) while keeping certificate checks on.
if os.environ.get("DIGEST_USE_SYSTEM_TRUST", "true").lower() == "true":
    import truststore
    truststore.inject_into_ssl()
state_dir = Path(os.environ.get("DIGEST_STATE_DIR", "var"))
state_dir = (state_dir if state_dir.is_absolute() else base_dir / state_dir).resolve()
state_dir.mkdir(parents=True, exist_ok=True)
secret_path = state_dir / "django-secret"
if not os.environ.get("DJANGO_SECRET_KEY") and not secret_path.exists():
    try:
        with secret_path.open("x", encoding="utf-8") as stream:
            stream.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or secret_path.read_text().strip()
DEBUG = os.environ.get("DJANGO_DEBUG", "true").lower() == "true"
ALLOWED_HOSTS = [v.strip() for v in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",") if v.strip()]
INSTALLED_APPS = ["django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles", "digest"]
MIDDLEWARE = ["django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware", "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware", "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware", "django.middleware.clickjacking.XFrameOptionsMiddleware"]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [base_dir / "templates"], "APP_DIRS": True, "OPTIONS": {"context_processors": ["django.template.context_processors.request", "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages", "digest.context_processors.app_context"]}}]
WSGI_APPLICATION = "config.wsgi.application"
database_path = Path(os.environ.get("DIGEST_DATABASE", "db.sqlite3"))
database_path = database_path if database_path.is_absolute() else base_dir / database_path
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(database_path), "OPTIONS": {"timeout": 30}}}
AUTH_PASSWORD_VALIDATORS = [{"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"}, {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"}, {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"}, {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"}]
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [base_dir / "static"]
STATIC_ROOT = base_dir / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATA_UPLOAD_MAX_MEMORY_SIZE = 1_000_000
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    if os.environ.get("DJANGO_TRUST_PROXY_SSL", "false").lower() == "true":
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Stage-one destination allowlist. Expand only with explicit recipient authorization.
DIGEST_ALLOWED_RECIPIENTS = frozenset(x.strip().lower() for x in os.environ.get("DIGEST_ALLOWED_RECIPIENTS", "yuxing081@outlook.com").split(",") if x.strip())
DIGEST_SEND_MODE = os.environ.get("DIGEST_SEND_MODE", "preview")
if DIGEST_SEND_MODE not in {"preview", "smtp"}:
    raise ValueError("DIGEST_SEND_MODE must be preview or smtp")
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend" if DIGEST_SEND_MODE == "smtp" else "django.core.mail.backends.filebased.EmailBackend"
EMAIL_FILE_PATH = state_dir / "mail"
EMAIL_HOST = os.environ.get("SMTP_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("SMTP_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("SMTP_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("SMTP_USE_TLS", "true").lower() == "true"
EMAIL_USE_SSL = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"
EMAIL_TIMEOUT = 30
DEFAULT_FROM_EMAIL = os.environ.get("SMTP_FROM", "papers@localhost")
DIGEST_PUBLIC_URL = os.environ.get("DIGEST_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
DIGEST_STATE_DIR = state_dir
DIGEST_MAX_ATTEMPTS = 3
# Hard safety ceiling for the initial daily deployment; profile limits may be lower.
DIGEST_DAILY_MAX_ITEMS = max(1, min(3, int(os.environ.get("DIGEST_DAILY_MAX_ITEMS", "3"))))
DIGEST_PROVIDER_MAX_PAGES = int(os.environ.get("DIGEST_PROVIDER_MAX_PAGES", "20"))
DIGEST_REQUEST_DELAY = float(os.environ.get("DIGEST_REQUEST_DELAY", "0.2"))
DIGEST_MAX_PUBLICATION_AGE_DAYS = int(os.environ.get("DIGEST_MAX_PUBLICATION_AGE_DAYS", "30"))
DIGEST_MAX_ABSTRACT_REQUESTS = int(os.environ.get("DIGEST_MAX_ABSTRACT_REQUESTS", "30"))
ELSEVIER_API_KEY = os.environ.get("ELSEVIER_API_KEY", "")
ELSEVIER_INST_TOKEN = os.environ.get("ELSEVIER_INST_TOKEN", "")
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "")
UNPAYWALL_EMAIL = os.environ.get("UNPAYWALL_EMAIL", "")
CROSSREF_MAILTO = os.environ.get("CROSSREF_MAILTO", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "")
DIGEST_CA_BUNDLE = os.environ.get("DIGEST_CA_BUNDLE", "")
DIGEST_DIRECT_HOSTS = tuple(host.strip().lower() for host in os.environ.get("DIGEST_DIRECT_HOSTS", "").split(",") if host.strip())
LOGGING = {"version": 1, "disable_existing_loggers": False, "handlers": {"console": {"class": "logging.StreamHandler"}}, "root": {"handlers": ["console"], "level": "WARNING"}, "loggers": {"urllib3": {"level": "WARNING"}, "django.server": {"level": "WARNING"}}}
