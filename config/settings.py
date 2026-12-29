"""Django 5.2 工程配置。

成员乙负责公共底座，此处只放工程级配置：
- SQLite + WAL（并发写不锁表，见协作文档 §3 第 9 条）
- 自定义账号模型 ``db.User``（账号与角色）
- 统一的模板、登录跳转、课件私有目录与 Trace 目录
- DeepSeek / Mock LLM 的运行参数（全部可用环境变量覆盖）

本地开发默认 ``DEBUG=True``；部署时用环境变量切到生产配置（成员甲负责 Caddy/Gunicorn）。
"""

from __future__ import annotations

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """读取项目根目录的 .env（本地开发用，已被 .gitignore 忽略）。

    只补充尚未设置的环境变量，不覆盖显式传入的部署环境变量；
    这样服务器上仍可用 systemd/EnvironmentFile 控制配置。
    """
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip().strip('"').strip("'")
        if name and name not in os.environ:
            os.environ[name] = value


_load_dotenv(BASE_DIR / ".env")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------
SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "dev-only-insecure-secret-key-change-me-in-production",
)
DEBUG = _env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = _env_list("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost,testserver")
CSRF_TRUSTED_ORIGINS = _env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "")

if not DEBUG:
    if (len(SECRET_KEY) < 50 or SECRET_KEY == "dev-only-insecure-secret-key-change-me-in-production"
            or "replace" in SECRET_KEY.lower() or "change-me" in SECRET_KEY.lower()):
        raise ImproperlyConfigured("生产环境必须设置至少 50 字符的随机 DJANGO_SECRET_KEY")
    # 仅在 Gunicorn 只监听本机且 Caddy 为唯一可信代理时启用。
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ---------------------------------------------------------------------------
# 应用与中间件
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "app.db",
    "app.auth",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "app.ui.auth.require_password_change",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# ---------------------------------------------------------------------------
# 模板（登录页与公共布局；教师端/学生端模板由甲/丙各自追加）
# ---------------------------------------------------------------------------
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "app" / "ui" / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "app.ui.context_processors.navigation",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# 数据库（SQLite + WAL，PRAGMA 见 app/db/apps.py）
# ---------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("DJANGO_DB_PATH", str(BASE_DIR / "db.sqlite3")),
        "OPTIONS": {
            # 建库 Worker 并发写时避免立刻抛 "database is locked"
            "timeout": 20,
            # Serialize short write transactions before reading their preconditions.
            "transaction_mode": "IMMEDIATE",
        },
        # 测试库使用文件而非内存共享缓存：内存库的 shared-cache 表锁不遵守
        # busy_timeout，会让并发幂等测试偶发 "database table is locked"。
        "TEST": {
            "NAME": os.environ.get(
                "DJANGO_TEST_DB_PATH", str(BASE_DIR / "test_db.sqlite3")
            )
        },
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# 账号与权限
# ---------------------------------------------------------------------------
AUTH_USER_MODEL = "db.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    {"NAME": "app.auth.passwords.ReservedPasswordValidator"},
]

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# 静态文件与私有数据目录
# ---------------------------------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "app" / "ui" / "static"]
STATIC_ROOT = Path(os.environ.get("DJANGO_STATIC_ROOT", str(BASE_DIR / "staticfiles")))

# 课件原件、Trace JSONL 均放在私有目录，禁止通过静态文件路径直接访问
COURSEWARE_ROOT = Path(
    os.environ.get("COURSEWARE_ROOT", str(BASE_DIR / "data" / "courseware"))
)
TRACE_DIR = Path(os.environ.get("TRACE_DIR", str(BASE_DIR / "data" / "trace")))

# 常规课件（≤16MB）优先在内存中缓冲上传，避免触发 TemporaryFileUploadHandler 落盘到慢速系统 TEMP 目录
FILE_UPLOAD_MAX_MEMORY_SIZE = int(
    os.environ.get("DJANGO_UPLOAD_MAX_MEMORY_BYTES", str(16 * 1024 * 1024))
)

# ---------------------------------------------------------------------------
# LLM 运行参数（DeepSeek JSON 模式）
# ---------------------------------------------------------------------------
LLM_MODE = os.environ.get("LLM_MODE", "auto")  # auto | api | mock
REVIEW_REVISIT_DAYS = max(0, int(os.environ.get("REVIEW_REVISIT_DAYS", "7")))
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
LLM_TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "60"))
LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "1"))

# 演示账号提示（仅 DEBUG 下显示在登录页，便于课程联调）
DEMO_LOGIN_HINT = (
    os.environ.get("DEMO_LOGIN_HINT", "t01 / Demo1234!（教师）　s01 / Demo1234!（学生）")
    if DEBUG
    else ""
)
DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "Demo1234!")

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain"},
    },
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}


# Isolated worker limits. No live API or production capacity implied.
ONLINE_CONCURRENCY = max(1, int(os.environ.get("ONLINE_CONCURRENCY", "2")))
ONLINE_USER_LIMIT = max(1, int(os.environ.get("ONLINE_USER_LIMIT", "3")))
ONLINE_LEASE_SECONDS = max(1, int(os.environ.get("ONLINE_LEASE_SECONDS", "60")))
ONLINE_DEADLINE_SECONDS = max(1, int(os.environ.get("ONLINE_DEADLINE_SECONDS", "300")))
ONLINE_MAX_RUNS = max(1, int(os.environ.get("ONLINE_MAX_RUNS", "2")))
