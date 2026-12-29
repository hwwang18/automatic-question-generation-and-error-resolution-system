"""R6 / P2-05: local HTMX, static collection, polling, and no-JS form fallback."""
from hashlib import sha256
import json
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from app.db import models as models


ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "app" / "ui" / "static" / "vendor" / "htmx"
EXPECTED_SHA256 = "e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447"
EXPECTED_SRI = "sha384-HGfztofotfshcF7+8n44JQL2oJmowVChPTg48S+jvZoztPfvwD79OC/LTtG6dMp+"


def test_htmx_vendor_asset_is_pinned_and_licensed():
    provenance = json.loads((VENDOR / "PROVENANCE.json").read_text(encoding="utf-8"))
    assert provenance["package"] == "htmx.org"
    assert provenance["version"] == "2.0.4"
    assert provenance["license"] == "0BSD"
    assert provenance["license_file"] == "LICENSE"
    assert provenance["source_url"] == "https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.4.tgz"
    assert provenance["source_integrity"] == (
        "sha512-HLxMCdfXDOJirs3vBZl/ZLoY+c7PfM4Ahr2Ad4YXh6d22T5ltbTXFFkpx9Tgb2vvmWFMbIc3LqN2ToNkZJvyYQ=="
    )
    assert provenance["source_sha256"] == (
        "a34988d1b9f005a458d593aa8d7486537cb878b8ac3b82703db1268983123ecc"
    )
    assert provenance["asset_sha256"] == EXPECTED_SHA256
    assert provenance["asset_sri"] == EXPECTED_SRI

    asset = (VENDOR / "htmx.min.js").read_bytes()
    assert sha256(asset).hexdigest() == EXPECTED_SHA256
    assert b"2.0.4" in asset
    license_text = (VENDOR / "LICENSE").read_text(encoding="utf-8")
    assert "Zero-Clause BSD" in license_text


def test_base_template_uses_local_htmx_only(client):
    page = client.get("/login/")
    assert page.status_code == 200
    html = page.content.decode("utf-8")
    assert "unpkg.com" not in html
    assert "/static/vendor/htmx/htmx.min.js" in html
    assert f'integrity="{EXPECTED_SRI}"' in html


def test_collectstatic_publishes_verified_htmx(tmp_path):
    with override_settings(STATIC_ROOT=str(tmp_path)):
        call_command("collectstatic", interactive=False, verbosity=0, clear=True)
    collected = tmp_path / "vendor" / "htmx" / "htmx.min.js"
    assert collected.is_file()
    assert sha256(collected.read_bytes()).hexdigest() == EXPECTED_SHA256
    assert (tmp_path / "vendor" / "htmx" / "PROVENANCE.json").is_file()
    assert (tmp_path / "vendor" / "htmx" / "LICENSE").is_file()
    source = Path(finders.find("vendor/htmx/htmx.min.js")).resolve()
    assert source == (VENDOR / "htmx.min.js").resolve()


@pytest.mark.django_db
def test_queued_job_poll_uses_local_htmx_and_updates(demo_mode, client):
    call_command("seed_demo", verbosity=0)
    teacher = models.User.objects.get(pk="t01")
    client.force_login(teacher)
    document = models.Document.objects.create(
        document_id="doc_poll", classroom_id="cls_01", course_id="c1",
        file_type=models.FileType.PPTX, version=1, original_name="poll.pptx",
        stored_path="private/poll.pptx", file_size=1, uploaded_by=teacher,
    )
    job = models.BuildJob.objects.create(
        job_id="job_poll", document=document, classroom_id="cls_01", course_id="c1",
        status="queued", progress_stage="queued",
    )
    url = f"/teacher/classes/cls_01/jobs/{job.job_id}/"
    page = client.get(url)
    assert page.status_code == 200
    full = page.content.decode("utf-8")
    assert "/static/vendor/htmx/htmx.min.js" in full
    assert 'hx-trigger="every 2s"' in full
    assert 'hx-get="/teacher/classes/cls_01/jobs/job_poll/"' in full

    job.status = "running"
    job.progress_stage = "extract"
    job.save(update_fields=["status", "progress_stage"])
    partial = client.get(url, HTTP_HX_REQUEST="true")
    assert partial.status_code == 200
    assert 'hx-trigger="every 2s"' in partial.content.decode("utf-8")
    assert "extract" in partial.content.decode("utf-8")

    job.status = "succeeded"
    job.progress_stage = "done"
    job.save(update_fields=["status", "progress_stage"])
    final = client.get(url, HTTP_HX_REQUEST="true")
    assert final.status_code == 200
    assert 'hx-trigger="every 2s"' not in final.content.decode("utf-8")
    assert "建库完成" in final.content.decode("utf-8")


@pytest.fixture
def student_question(demo_mode, db):
    call_command("seed_demo", verbosity=0)
    kp = models.KnowledgePoint.objects.create(
        kp_id="K07", course_id="c1", classroom_id="cls_01", title="过拟合",
        summary="训练与验证表现不一致", sources=[],
    )
    question = models.Question.objects.create(
        q_id="Q07", kp=kp, stem="哪种情况是过拟合？", answer="A",
        evidence={"document_id": "doc_01", "page": 5, "block_id": "p5-b2",
                  "start": 0, "end": 5, "quote": "训练与验证", "match": "exact"},
        difficulty=0.5,
    )
    for index, option in enumerate("ABCD"):
        models.QuestionOption.objects.create(
            question=question, option_id=option, text=f"选项{option}",
            why_wrong="忽视验证表现" if option != "A" else "", order=index,
        )
    return question


def test_practice_form_submits_without_htmx(client, student_question):
    client.force_login(models.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/Q07/")
    assert page.status_code == 200
    html = page.content.decode("utf-8")
    assert 'method="post"' in html
    assert 'action="/student/classes/cls_01/questions/Q07/submit/"' in html
    assert 'hx-post="/student/classes/cls_01/questions/Q07/submit/"' in html

    response = client.post(
        "/student/classes/cls_01/questions/Q07/submit/",
        {"attempt_id": "nojs", "selected_option": "C", "latency_s": "1"},
    )
    assert response.status_code == 200
    assert "student/result.html" in {template.name for template in response.templates}
    assert models.Attempt.objects.filter(pk="nojs").exists()
    assert models.WrongItem.objects.filter(student_id="s01").exists()
