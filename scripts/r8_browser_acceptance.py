#!/usr/bin/env python3
"""R8 real-browser acceptance check on an isolated Django instance.

The check creates its own temporary SQLite database, uploads and trace
directories, seeds the demo accounts plus one queued build job and one
practice question, starts an isolated runserver on a free localhost port, and
drives a headless Firefox through geckodriver. Public network access is
blocked with a dead HTTP/HTTPS proxy while localhost is bypassed.

Covered checks:
  - anonymous redirect to /login/;
  - login and plain POST answer with JavaScript disabled;
  - teacher HTMX polling changes from queued to running to succeeded and stops;
  - page resources are local-only and the local htmx asset is loaded;
  - teacher/student cross-class pages return 404;
  - student history is restricted to the logged-in student.

Usage:
    python scripts/r8_browser_acceptance.py
    python scripts/r8_browser_acceptance.py --artifacts-dir /tmp/r8-browser

Requires Firefox and geckodriver. Override binaries with FIREFOX_BINARY and
GECKODRIVER_BINARY. No real LLM, formal database, or upload is used.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "R8Browser!234"
STEM = "R8_BROWSER_UNIQUE_STEM_7f3a"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def find_binary(env_name: str, candidates: tuple[str, ...]) -> str:
    override = os.environ.get(env_name)
    if override:
        path = Path(override)
        if not path.is_file():
            raise SystemExit(f"{env_name} does not point to a file: {path}")
        return str(path)
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    for name in dict.fromkeys(Path(candidate).name for candidate in candidates):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit(
        f"Cannot find {env_name}; set {env_name} to the executable path"
    )


def wait_for(predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as exc:  # page may be between navigations
            last = exc
        time.sleep(0.25)
    raise AssertionError(f"timeout: {message}; last={last!r}")


class WebDriver:
    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.session: str | None = None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, payload=None, timeout: float = 120):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base + path, data=body, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            raise RuntimeError(f"WebDriver {method} {path} -> {exc.code}: {detail}") from exc

    def start(self, prefs: dict) -> None:
        payload = {
            "capabilities": {
                "alwaysMatch": {
                    "browserName": "firefox",
                    "acceptInsecureCerts": True,
                    "moz:firefoxOptions": {
                        "args": ["-headless", "-no-remote"],
                        "prefs": prefs,
                    },
                }
            }
        }
        value = self.request("POST", "/session", payload, timeout=180)["value"]
        self.session = value["sessionId"]

    def stop(self) -> None:
        if not self.session:
            return
        try:
            self.request("DELETE", f"/session/{self.session}", {}, timeout=30)
        except Exception:
            pass
        self.session = None

    @property
    def sid(self) -> str:
        if not self.session:
            raise RuntimeError("WebDriver session is not running")
        return self.session

    def get(self, url: str) -> None:
        self.request("POST", f"/session/{self.sid}/url", {"url": url}, timeout=60)

    def url(self) -> str:
        return self.request("GET", f"/session/{self.sid}/url")["value"]

    def source(self) -> str:
        return self.request("GET", f"/session/{self.sid}/source")["value"]

    def find(self, selector: str) -> str:
        value = self.request(
            "POST", f"/session/{self.sid}/element",
            {"using": "css selector", "value": selector},
        )["value"]
        for key in ("element-6066-11e4-a52e-4f735466cecf", "ELEMENT"):
            if key in value:
                return value[key]
        raise RuntimeError(f"no element id in {value!r}")

    def click(self, element: str) -> None:
        self.request("POST", f"/session/{self.sid}/element/{element}/click", {})

    def type(self, element: str, text: str) -> None:
        self.request(
            "POST", f"/session/{self.sid}/element/{element}/value",
            {"text": text, "value": list(text)},
        )

    def clear_cookies(self) -> None:
        self.request("DELETE", f"/session/{self.sid}/cookie", {})

    def execute(self, script: str, args=None):
        return self.request(
            "POST", f"/session/{self.sid}/execute/sync",
            {"script": script, "args": args or []},
        )["value"]

    def execute_async(self, script: str, args=None, timeout: float = 20):
        self.request(
            "POST", f"/session/{self.sid}/timeouts",
            {"script": int(timeout * 1000)},
        )
        return self.request(
            "POST", f"/session/{self.sid}/execute/async",
            {"script": script, "args": args or []}, timeout=timeout + 10,
        )["value"]

    def screenshot(self, path: Path) -> None:
        encoded = self.request("GET", f"/session/{self.sid}/screenshot")["value"]
        path.write_bytes(base64.b64decode(encoded))


BLOCKING_PREFS = {
    "network.proxy.type": 1,
    "network.proxy.http": "127.0.0.1",
    "network.proxy.http_port": 9,
    "network.proxy.ssl": "127.0.0.1",
    "network.proxy.ssl_port": 9,
    "network.proxy.no_proxies_on": "localhost,127.0.0.1",
    "network.proxy.allow_hijacking_localhost": False,
    "app.update.disabledForTesting": True,
    "services.settings.server": "http://127.0.0.1:9/",
    "datareporting.policy.dataSubmissionEnabled": False,
    "toolkit.telemetry.enabled": False,
    "browser.safebrowsing.malware.enabled": False,
    "browser.safebrowsing.phishing.enabled": False,
    "network.captive-portal-service.enabled": False,
    "network.connectivity-service.enabled": False,
}


def prefs(javascript: bool) -> dict:
    values = dict(BLOCKING_PREFS)
    values["javascript.enabled"] = javascript
    return values


def login(driver: WebDriver, base_url: str, username: str) -> None:
    driver.get(base_url + "/login/")
    wait_for(lambda: "登录系统" in driver.source(), 20, "login page did not load")
    driver.type(driver.find("#username"), username)
    driver.type(driver.find("#password"), PASSWORD)
    driver.click(driver.find("#login-form button[type=submit]"))
    wait_for(lambda: "/login/" not in driver.url(), 20, f"login did not leave login page for {username}")
    wait_for(lambda: "登录系统" not in driver.source(), 20, f"login page still visible for {username}")


def seed_fixtures() -> None:
    from django.core.management import call_command
    from app.db import models as db

    call_command("migrate", verbosity=0, interactive=False)
    call_command("seed_demo", password=PASSWORD, verbosity=0)
    teacher = db.User.objects.get(pk="t01")
    classroom = db.Classroom.objects.get(pk="cls_01")
    document = db.Document.objects.create(
        document_id="doc_r8", classroom=classroom, course=classroom.course,
        uploaded_by=teacher, file_type="pdf", version=1,
        original_name="r8-browser.pdf", stored_path="isolated/r8-browser.pdf",
        file_size=1,
    )
    quote = "R8 浏览器验收原文块：用于确认页面与隔离边界。"
    source = {
        "document_id": document.document_id, "page": 1, "block_id": "p1-b1",
        "start": 0, "end": len(quote), "quote": quote, "match": "exact",
    }
    kp = db.KnowledgePoint.objects.create(
        kp_id="kp_r8", course=classroom.course, classroom=classroom,
        title="R8 浏览器验收", summary=quote, sources=[source], difficulty=0.5,
    )
    question = db.Question.objects.create(
        q_id="q_r8", kp=kp, stem=STEM, answer="A", evidence=source, difficulty=0.5,
    )
    for index, option_id in enumerate("ABCD"):
        db.QuestionOption.objects.create(
            question=question, option_id=option_id,
            text="正确选项" if option_id == "A" else f"干扰选项 {option_id}",
            why_wrong="" if option_id == "A" else "不是原文支持的答案", order=index,
        )
    db.BuildJob.objects.create(
        job_id="job_r8", document=document, classroom_id=classroom.class_id,
        course_id=classroom.course_id, status="queued", progress_stage="queued",
    )


def wait_for_http(url: str, timeout: float = 40) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=3) as response:
                if response.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.4)
    raise RuntimeError(f"local server did not become ready at {url}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts-dir", help="Save logs, JSON, and screenshots")
    parser.add_argument("--keep", action="store_true", help="Keep the temporary workspace")
    args = parser.parse_args()

    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    base = Path(tempfile.mkdtemp(prefix="r8-browser-"))
    artifacts = Path(args.artifacts_dir).resolve() if args.artifacts_dir else None
    if artifacts:
        artifacts.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_DEBUG": "true",
        "DJANGO_SECRET_KEY": "r8-browser-isolated-secret",
        "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost",
        "DJANGO_CSRF_TRUSTED_ORIGINS": "",
        "LLM_MODE": "mock",
        "DJANGO_DB_PATH": str(base / "base.sqlite3"),
        "DJANGO_TEST_DB_PATH": str(base / "test.sqlite3"),
        "TRACE_DIR": str(base / "traces"),
        "COURSEWARE_ROOT": str(base / "uploads"),
        "DEMO_PASSWORD": PASSWORD,
        "PYTHONUNBUFFERED": "1",
    })
    os.environ.update(env)
    # Keep httpx from parsing an unrelated host no_proxy entry on this machine.
    os.environ["no_proxy"] = "localhost,127.0.0.1"
    os.environ["NO_PROXY"] = "localhost,127.0.0.1"

    server = None
    gecko = None
    opened: list = []
    checks: list[str] = []
    result: dict = {}
    exit_code = 1
    server_log_path = base / "server.log"
    gecko_log_path = base / "geckodriver.log"
    driver: WebDriver | None = None
    try:
        import django
        django.setup()
        from django.conf import settings
        from app.db import models as db

        configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
        assert configured_db.is_relative_to(base.resolve()), configured_db
        assert settings.LLM_MODE == "mock"
        seed_fixtures()

        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        server_log = server_log_path.open("wb")
        opened.append(server_log)
        server = subprocess.Popen(
            [sys.executable, "manage.py", "runserver", f"127.0.0.1:{port}", "--noreload"],
            cwd=str(ROOT), env=env, stdout=server_log, stderr=subprocess.STDOUT,
        )
        wait_for_http(base_url + "/login/")
        checks.append("isolated runserver ready")

        firefox = find_binary("FIREFOX_BINARY", (
            "/snap/firefox/current/usr/lib/firefox/firefox",
            "/usr/lib/firefox/firefox",
            "/usr/bin/firefox",
        ))
        geckodriver = find_binary("GECKODRIVER_BINARY", (
            "/snap/firefox/current/usr/lib/firefox/geckodriver",
            "/usr/local/bin/geckodriver",
            "/usr/bin/geckodriver",
            "/snap/bin/geckodriver",
        ))
        firefox_home = base / "firefox-home"
        firefox_runtime = base / "firefox-runtime"
        firefox_home.mkdir(mode=0o700)
        firefox_runtime.mkdir(mode=0o700)
        browser_env = os.environ.copy()
        browser_env.update({
            "HOME": str(firefox_home),
            "XDG_RUNTIME_DIR": str(firefox_runtime),
            "XDG_CACHE_HOME": str(firefox_home / ".cache"),
            "XDG_CONFIG_HOME": str(firefox_home / ".config"),
            "MOZ_HEADLESS": "1",
            "MOZ_DISABLE_CONTENT_SANDBOX": "1",
            "MOZ_DISABLE_GMP_SANDBOX": "1",
        })
        gecko_port = free_port()
        gecko_log = gecko_log_path.open("wb")
        opened.append(gecko_log)
        gecko = subprocess.Popen(
            [geckodriver, "--port", str(gecko_port), "--binary", firefox],
            env=browser_env, stdout=gecko_log, stderr=subprocess.STDOUT,
        )
        wait_for_http(f"http://127.0.0.1:{gecko_port}/status")

        driver = WebDriver(gecko_port)
        driver.start(prefs(javascript=False))
        checks.append("headless Firefox session started")

        # 1. Anonymous access must redirect to login.
        driver.get(base_url + "/student/")
        wait_for(lambda: "/login/" in driver.url(), 20, "anonymous request did not redirect")
        checks.append("anonymous redirect to login")

        # 2. Login and answer with JavaScript disabled: plain POST fallback.
        login(driver, base_url, "s01")
        driver.get(base_url + "/student/classes/cls_01/questions/q_r8/")
        wait_for(lambda: STEM in driver.source(), 20, "practice question did not render")
        page = driver.source()
        assert 'method="post"' in page and "questions/q_r8/submit/" in page
        driver.click(driver.find('input[name="selected_option"][value="B"]'))
        driver.click(driver.find("#practice-form button[type=submit]"))
        wait_for(lambda: "判分结果" in driver.source(), 25, "plain POST result page did not render")
        assert "回答错误" in driver.source()
        wait_for(
            lambda: db.Attempt.objects.filter(student_id="s01", question_id="q_r8").exists(),
            15, "plain POST did not persist the attempt",
        )
        attempt = db.Attempt.objects.get(student_id="s01", question_id="q_r8")
        assert attempt.is_correct is False
        checks.append("no-JS login and plain POST answer persisted")
        if artifacts:
            driver.screenshot(artifacts / "student-nojs-result.png")

        # s01 history contains the attempt; s02 history must not.
        driver.get(base_url + "/student/classes/cls_01/history/")
        wait_for(lambda: "已做题目记录" in driver.source(), 20, "s01 history did not render")
        assert STEM in driver.source()
        checks.append("s01 history shows own attempt")
        driver.stop()

        # 3. Teacher session: local htmx, blocked public network, polling.
        driver.start(prefs(javascript=True))
        teacher = driver
        login(teacher, base_url, "t01")
        user_agent = teacher.execute("return navigator.userAgent;")
        wait_for(
            lambda: teacher.execute("return typeof window.htmx !== 'undefined';"),
            20, "local htmx did not load",
        )
        resources = teacher.execute(
            "return performance.getEntriesByType('resource').map(e => e.name);"
        )
        assert resources and all(name.startswith(base_url) for name in resources), resources
        assert any("/static/vendor/htmx/htmx.min.js" in name for name in resources), resources
        external = teacher.execute_async(
            "const done = arguments[arguments.length - 1];"
            "fetch('https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js',"
            "{mode: 'no-cors', cache: 'no-store'})"
            ".then(() => done('reachable')).catch(() => done('blocked'));"
        )
        assert external == "blocked", external
        checks.append("local htmx only; public CDN request blocked")

        teacher.get(base_url + "/teacher/classes/cls_01/jobs/job_r8/")
        wait_for(lambda: "建库任务状态" in teacher.source(), 20, "job page did not render")
        assert 'hx-trigger="every 2s"' in teacher.source()
        db.BuildJob.objects.filter(pk="job_r8").update(
            status="running", progress_stage="extracting"
        )
        wait_for(
            lambda: "正在抽取" in teacher.source(), 20,
            "HTMX polling did not show the running stage",
        )
        db.BuildJob.objects.filter(pk="job_r8").update(
            status="succeeded", progress_stage="succeeded",
            kp_count=1, active_question_count=1, needs_review_count=0,
        )
        wait_for(lambda: "建库完成" in teacher.source(), 25, "HTMX polling did not finish")
        wait_for(
            lambda: 'hx-trigger="every 2s"' not in teacher.source(), 15,
            "HTMX polling did not stop at terminal state",
        )
        checks.append("teacher HTMX polling updated and stopped at terminal state")
        if artifacts:
            teacher.screenshot(artifacts / "teacher-job-terminal.png")

        # 4. Cross-class teacher access is rejected.
        teacher.get(base_url + "/teacher/classes/cls_02/report/")
        wait_for(lambda: "Page not found" in teacher.source(), 20, "cross-class teacher 404 missing")
        checks.append("teacher cross-class access returns 404")

        # 5. Student s03 from cls_02 cannot open cls_01.
        teacher.clear_cookies()
        other = teacher
        login(other, base_url, "s03")
        other.get(base_url + "/student/classes/cls_01/practice/")
        wait_for(lambda: "Page not found" in other.source(), 20, "cross-class student 404 missing")
        other.get(base_url + "/student/classes/cls_02/practice/")
        wait_for(lambda: "Page not found" not in other.source(), 20, "own class was blocked")
        checks.append("student cross-class 404; own class still available")

        # 6. s02 in cls_01 must not see s01 history.
        other.clear_cookies()
        same_class = other
        login(same_class, base_url, "s02")
        same_class.get(base_url + "/student/classes/cls_01/history/")
        wait_for(lambda: "已做题目记录" in same_class.source(), 20, "s02 history did not render")
        assert STEM not in same_class.source()
        checks.append("same-class student cannot see another student history")

        result = {
            "ok": True,
            "browser": {
                "name": "Firefox",
                "user_agent": user_agent,
                "firefox_binary": firefox,
                "geckodriver": geckodriver,
                "javascript_disabled_session": True,
                "public_network": "blocked via dead HTTP/HTTPS proxy",
            },
            "environment": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "base_url": base_url,
                "db": str(configured_db),
                "llm_mode": "mock",
            },
            "checks": checks,
            "resources": resources,
            "external_probe": external,
            "artifacts": sorted(p.name for p in artifacts.iterdir()) if artifacts else [],
        }
        exit_code = 0
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "checks": checks}
        raise
    finally:
        if driver is not None:
            try:
                driver.stop()
            except Exception:
                pass
        for process in (server, gecko):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
        for handle in opened:
            try:
                handle.close()
            except Exception:
                pass
        if artifacts:
            for source, name in ((server_log_path, "server.log"), (gecko_log_path, "geckodriver.log")):
                if source.is_file():
                    shutil.copyfile(source, artifacts / name)
            (artifacts / "browser-acceptance.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result["workspace"] = str(base)

    print("R8_BROWSER_ACCEPTANCE " + json.dumps(result, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())