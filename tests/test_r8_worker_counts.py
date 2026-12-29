"""R8: worker completion logs must use the post-publication question counts."""

from __future__ import annotations

from io import StringIO
import logging

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client

from app.core.llm import MockLLM
from app.db import models as db
from app.worker.runner import build_default_worker
from tests.test_course_pipeline import QUOTE, choice, content


STEM = "R8 worker log count consistency stem"


def _llm(answer: str) -> MockLLM:
    question = choice(STEM)
    if answer == "B":
        question["answer"] = "B"
        question["options"][0]["why_wrong"] = "Training error is high, not low"
        question["options"][1]["why_wrong"] = None
    return MockLLM(responses={
        "A1": {"items": [{"title": "Overfitting", "summary": "Different errors",
                          "quote": QUOTE, "difficulty": 0.5, "kind": "definition"}]},
        "A2": {"questions": [question]},
    })


def _upload_and_build(teacher: Client, answer: str) -> db.BuildJob:
    before = set(db.BuildJob.objects.values_list("pk", flat=True))
    response = teacher.post("/teacher/classes/cls_01/documents/", {
        "file": SimpleUploadedFile("r8-worker-count.pptx", content("pptx")),
    })
    assert response.status_code == 302
    job = db.BuildJob.objects.exclude(pk__in=before).get()
    assert build_default_worker(llm=_llm(answer), max_workers=1).run_once()
    job.refresh_from_db()
    return job


@pytest.mark.django_db(transaction=True)
def test_worker_completion_log_reports_post_publication_counts(
    demo_mode, settings, tmp_path, monkeypatch, caplog
):
    settings.COURSEWARE_ROOT = tmp_path / "courseware"
    settings.TRACE_DIR = tmp_path / "trace"
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    monkeypatch.setenv("LLM_MODE", "mock")
    call_command("seed_demo", stdout=StringIO())
    teacher = Client()
    teacher.force_login(db.User.objects.get(pk="t01"))

    first = _upload_and_build(teacher, "A")
    assert (first.status, first.active_question_count, first.needs_review_count) == (
        "succeeded", 1, 0,
    )
    assert db.Question.objects.filter(status="active", variant_of__isnull=True).count() == 1

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.worker.runner"):
        second = _upload_and_build(teacher, "B")
    assert (second.status, second.active_question_count, second.needs_review_count) == (
        "succeeded", 0, 1,
    )
    conflict = db.Question.objects.get(status="needs_review")
    assert conflict.decision_reason.startswith("答案或引文冲突")
    assert "开放题=0 待复核=1" in caplog.text, caplog.text
