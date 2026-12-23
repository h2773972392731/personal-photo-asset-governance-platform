import json
import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
DEBUG = os.environ.get("PHOTO_DEBUG") == "1"
SECRET_KEY = os.environ.get("PHOTO_SECRET_KEY") or (
    "photo-governance-local-development" if DEBUG else ""
)
if not SECRET_KEY:
    raise ImproperlyConfigured("请设置 PHOTO_SECRET_KEY")

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    *[
        host.strip()
        for host in os.environ.get("PHOTO_ALLOWED_HOSTS", "").split(",")
        if host.strip()
    ],
]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "catalog",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "catalog.operation_views.operation_navigation",
            ]
        },
    }
]

PHOTO_DATA_DIR = Path(os.environ.get("PHOTO_DATA_DIR", BASE_DIR / ".local"))
PHOTO_SHARED_PREVIEW_DIR = os.environ.get("PHOTO_SHARED_PREVIEW_DIR", "")
PHOTO_OPERATIONS_FOLLOW_SELECTION = (
    os.environ.get("PHOTO_OPERATIONS_FOLLOW_SELECTION") == "1"
)
PHOTO_FOLDER_ROOT = os.environ.get("PHOTO_FOLDER_ROOT", "")
PHOTO_FOLDER_LEGACY = os.environ.get("PHOTO_FOLDER_LEGACY", "测试照片/2026-11")
PHOTO_FOLDER_EXCLUDED = json.loads(os.environ.get(
    "PHOTO_FOLDER_EXCLUDED", '["隔离区", "测试照片/隔离区-18082"]'
))
PHOTO_SOURCES = json.loads(os.environ.get("PHOTO_SOURCES", "{}"))
if not isinstance(PHOTO_SOURCES, dict) or any(
    not isinstance(path, str) or not Path(path).is_absolute()
    for path in PHOTO_SOURCES.values()
):
    raise ImproperlyConfigured("PHOTO_SOURCES 必须将来源标识映射到绝对路径")

PHOTO_CREATE_QUARANTINE = os.environ.get("PHOTO_CREATE_QUARANTINE") == "1"
PHOTO_LEGACY_QUARANTINES = json.loads(os.environ.get("PHOTO_LEGACY_QUARANTINES", "[]"))
PHOTO_QUARANTINE_DIRS = json.loads(os.environ.get("PHOTO_QUARANTINE_DIRS", "{}"))
PHOTO_FINDER_LINKS = os.environ.get("PHOTO_FINDER_LINKS") == "1"
PHOTO_EXECUTION_ENABLED = os.environ.get("PHOTO_EXECUTION_ENABLED", "1") == "1"
PHOTO_ALLOW_WHOLE_GROUP_ISOLATION = (
    os.environ.get("PHOTO_ALLOW_WHOLE_GROUP_ISOLATION") == "1"
)
SESSION_COOKIE_NAME = os.environ.get("PHOTO_SESSION_COOKIE", "sessionid")
CSRF_COOKIE_NAME = os.environ.get("PHOTO_CSRF_COOKIE", "csrftoken")

PHOTO_EXIFTOOL = os.environ.get("PHOTO_EXIFTOOL", "")
PHOTO_OPERATION_ROOTS = json.loads(
    os.environ.get("PHOTO_OPERATION_ROOTS", "{}")
)
if not isinstance(PHOTO_OPERATION_ROOTS, dict):
    raise ImproperlyConfigured("PHOTO_OPERATION_ROOTS 必须是来源映射对象")
PHOTO_SMB_SECRET = Path("/run/secrets/photo_smb")
PHOTO_EXERCISE_ROOT = os.environ.get("PHOTO_EXERCISE_ROOT", "")
if PHOTO_EXERCISE_ROOT and not Path(PHOTO_EXERCISE_ROOT).is_absolute():
    raise ImproperlyConfigured("演示照片目录必须使用绝对路径")
PHOTO_PREVIEW_LIMIT = (
    int(os.environ.get("PHOTO_PREVIEW_LIMIT_GIB", "20")) * 1024**3
)

if os.environ.get("PHOTO_DATABASE") == "sqlite":
    PHOTO_DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": PHOTO_DATA_DIR / "dev.sqlite3",
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB", "photos"),
            "USER": os.environ.get("POSTGRES_USER", "photos"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
            "HOST": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        }
    }

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_TZ = True
STATIC_URL = "/static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = (
    os.environ.get("PHOTO_HTTPS") == "1"
)
