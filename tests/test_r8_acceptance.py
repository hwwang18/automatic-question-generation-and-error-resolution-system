"""R8 / CR-20261229-01: browser fallback and deployment acceptance contracts."""

from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "app" / "ui" / "templates"
STATIC = ROOT / "app" / "ui" / "static"
DEPLOY = ROOT / "deploy"

EXTERNAL_URL = re.compile(r'(?:src|href)\s*=\s*["\'](?:https?:)?//', re.IGNORECASE)
EXTERNAL_CSS = re.compile(r'(?:url\(\s*["\']?|@import\s+["\'])(?:https?:)?//', re.IGNORECASE)
FORM_TAG = re.compile(r"<form\b[^>]*>", re.IGNORECASE | re.DOTALL)
NON_FORM_STATE_CHANGE = re.compile(
    r"<(?!\s*/?form\b)[^>]*\bhx-(?:post|put|patch|delete)\s*=",
    re.IGNORECASE | re.DOTALL,
)


def _template_files():
    return sorted(TEMPLATES.rglob("*.html"))


def test_templates_do_not_load_public_cdn_or_remote_assets():
    offenders = []
    for path in _template_files():
        text = path.read_text(encoding="utf-8")
        for match in EXTERNAL_URL.finditer(text):
            offenders.append(f"{path.relative_to(ROOT)}: {match.group(0)}")
        assert "unpkg.com" not in text, path
    assert offenders == []


def test_local_stylesheets_do_not_import_remote_assets():
    offenders = []
    for path in sorted(STATIC.rglob("*.css")):
        if "vendor" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for match in EXTERNAL_CSS.finditer(text):
            offenders.append(f"{path.relative_to(ROOT)}: {match.group(0)}")
    assert offenders == []


def test_every_form_keeps_a_plain_post_or_get_submission_path():
    for path in _template_files():
        text = path.read_text(encoding="utf-8")
        for match in FORM_TAG.finditer(text):
            tag = match.group(0)
            assert re.search(r"\bmethod\s*=\s*[\"\'](?:post|get)", tag, re.I), (
                path, tag[:160]
            )
        assert not NON_FORM_STATE_CHANGE.search(text), (
            f"state-changing htmx attribute outside a form in {path}",
        )
        for match in FORM_TAG.finditer(text):
            tag = match.group(0)
            if re.search(r"\bhx-(?:post|put|patch|delete)\s*=", tag, re.I):
                assert re.search(r"\bmethod\s*=\s*[\"\']post", tag, re.I), (
                    path, tag[:160],
                )
                assert re.search(r"\baction\s*=\s*[\"\'][^\"\']+", tag, re.I), (
                    f"hx mutation form without a no-JS action in {path}: {tag[:160]}"
                )


def test_caddyfile_serves_static_and_never_exposes_private_uploads():
    raw = (DEPLOY / "Caddyfile").read_text(encoding="utf-8")
    # Only active directives matter; the file comments deliberately name the
    # private upload directory to explain why it must never be served.
    caddy = "\n".join(
        line.split("#", 1)[0].strip() for line in raw.splitlines()
    )
    assert "handle_path /static/*" in caddy
    assert "root * /srv/courseware/staticfiles" in caddy
    assert "reverse_proxy 127.0.0.1:8000" in caddy
    assert "header_up X-Forwarded-Proto https" in caddy
    assert "tls internal" in caddy
    assert "request_body" in caddy and "max_size 55MB" in caddy
    assert "/srv/courseware/data" not in caddy
    assert "uploads" not in caddy
    assert "handle_path /data" not in caddy


def test_systemd_units_use_production_working_directory_and_both_workers():
    gunicorn = (DEPLOY / "gunicorn.service").read_text(encoding="utf-8")
    worker = (DEPLOY / "courseware-worker.service").read_text(encoding="utf-8")
    online = (DEPLOY / "courseware-online.service").read_text(encoding="utf-8")
    for unit in (gunicorn, worker, online):
        assert "EnvironmentFile=/srv/courseware/.env" in unit
        assert "WorkingDirectory=/srv/courseware/repo" in unit
        assert "User=www-data" in unit
        assert "Group=www-data" in unit
        assert "Restart=always" in unit
    assert "--bind 127.0.0.1:8000" in gunicorn
    assert "--workers 3" in gunicorn and "--threads 2" in gunicorn
    assert "--timeout 60" in gunicorn
    assert "--reload" not in gunicorn
    assert "-m app.worker.runner" in worker
    assert "manage.py online_worker" in online
    assert "courseware-online" not in worker


def test_setup_script_creates_private_directories_and_checks_local_htmx():
    script = (DEPLOY / "setup_ubuntu.sh").read_text(encoding="utf-8")
    for directory in ("data/uploads", "data/traces", "backups", "logs", "staticfiles"):
        assert directory in script
    assert "chmod 750" in script
    for asset in ("htmx.min.js", "LICENSE", "PROVENANCE.json"):
        assert asset in script
    for unit in ("gunicorn.service", "courseware-worker.service", "courseware-online.service"):
        assert unit in script
    assert "systemctl daemon-reload" in script
    assert "collectstatic" in script


def test_env_example_has_no_real_secret_and_uses_absolute_private_paths():
    env = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    values = {}
    for line in env.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values[name.strip()] = value.strip()
    assert values["DJANGO_DEBUG"] == "false"
    assert values["DJANGO_DB_PATH"] == "/srv/courseware/data/db.sqlite3"
    assert values["COURSEWARE_ROOT"] == "/srv/courseware/data/uploads"
    assert values["TRACE_DIR"] == "/srv/courseware/data/traces"
    assert values["DJANGO_STATIC_ROOT"] == "/srv/courseware/staticfiles"
    assert values["DEEPSEEK_API_KEY"].startswith("sk-replace")
    assert values["DJANGO_SECRET_KEY"].startswith("replace")
    assert "replace" in values["DEMO_PASSWORD"]
    assert all(values[name] for name in ("ONLINE_CONCURRENCY", "ONLINE_USER_LIMIT",
                                        "ONLINE_LEASE_SECONDS", "ONLINE_DEADLINE_SECONDS",
                                        "ONLINE_MAX_RUNS"))


def test_deployment_manual_covers_upgrade_checks_and_pending_server_evidence():
    manual = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "check_admin_access" in manual
    assert "collectstatic --noinput" in manual
    assert "courseware-online" in manual and "courseware-worker" in manual
    assert "D5 服务器复验" in manual
    assert "待填" in manual or "待验证" in manual or "服务器核验" in manual
