from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import close_old_connections
from django.test import Client

from app.core.llm import MockLLM
from app.db import models as db
from app.worker.runner import build_default_worker, DjangoBuildJobStore
from tests.test_course_pipeline import QUOTE, choice, content

STEM = "A model performs well in training but poorly on validation. What is this?"


@pytest.fixture
def setup(demo_mode, settings, tmp_path, monkeypatch):
    settings.COURSEWARE_ROOT = tmp_path / "courseware"
    settings.TRACE_DIR = tmp_path / "trace"
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    monkeypatch.setenv("LLM_MODE", "mock")
    call_command("seed_demo", stdout=StringIO())
    teacher, student = Client(), Client()
    teacher.force_login(db.User.objects.get(pk="t01"))
    student.force_login(db.User.objects.get(pk="s01"))
    return teacher, student


def upload(teacher, kind="pptx", classroom="cls_01", name=None):
    before = set(db.BuildJob.objects.values_list("pk", flat=True))
    response = teacher.post(f"/teacher/classes/{classroom}/documents/", {
        "file": SimpleUploadedFile(name or f"lesson.{kind}", content(kind))})
    assert response.status_code == 302
    return db.BuildJob.objects.exclude(pk__in=before).get()


def llm_for(stem=STEM, answer="A", evidence=QUOTE):
    question = choice(stem)
    question["evidence_quote"] = evidence
    question["answer"] = answer
    if answer != "A":
        question["options"][0]["why_wrong"] = "Different interpretation"
    return MockLLM(responses={
        "A1": {"items": [{"title": "Overfitting", "summary": "Different errors", "quote": QUOTE, "difficulty": 0.5, "kind": "definition"}]},
        "A2": {"questions": [question]},
    })


def build(stem=STEM, answer="A", store=None, evidence=QUOTE):
    worker = build_default_worker(llm=llm_for(stem, answer, evidence), max_workers=1)
    if store is not None:
        worker.store = store
    assert worker.run_once()


def rows(classroom="cls_01"):
    return db.Question.objects.filter(kp__classroom_id=classroom, variant_of__isnull=True)


def assert_duplicate():
    assert rows().filter(status="active").count() == 1
    duplicate = rows().get(status="rejected")
    assert "重复" in duplicate.decision_reason
    return duplicate


@pytest.mark.django_db(transaction=True)
def test_same_document_uploaded_twice(setup):
    teacher, _ = setup
    first = upload(teacher)
    build()
    second = upload(teacher)
    build()
    first.refresh_from_db(); second.refresh_from_db()
    assert first.status == second.status == "succeeded"
    assert first.document_id != second.document_id
    assert_duplicate()


@pytest.mark.django_db(transaction=True)
def test_equivalent_pdf_and_pptx_keep_both_originals(setup):
    teacher, _ = setup
    one = upload(teacher, "pdf")
    build()
    two = upload(teacher, "pptx")
    build()
    assert_duplicate()
    one.document.refresh_from_db(); two.document.refresh_from_db()
    assert one.document.file_type == "pdf" and two.document.file_type == "pptx"
    assert one.document_id != two.document_id
    from pathlib import Path
    assert Path(one.document.stored_path).read_bytes() == content("pdf")
    assert Path(two.document.stored_path).is_file()


@pytest.mark.django_db(transaction=True)
def test_nfkc_and_whitespace_duplicate(setup):
    teacher, _ = setup
    upload(teacher); build()
    upload(teacher); build("Ａ model  performs well in training but poorly on validation. What is this?")
    duplicate = assert_duplicate()
    assert duplicate.stem.startswith("Ａ model  ")


@pytest.mark.django_db(transaction=True)
def test_same_stem_allowed_in_separate_classes(setup):
    teacher, _ = setup
    # The seeded second class belongs to a different teacher.
    other = Client(); other.force_login(db.User.objects.get(pk="t02"))
    upload(teacher); build()
    upload(other, classroom="cls_02"); build()
    assert rows("cls_01").filter(status="active").count() == 1
    assert rows("cls_02").filter(status="active").count() == 1


@pytest.mark.django_db(transaction=True)
def test_parallel_commits_leave_one_open(setup):
    teacher, _ = setup
    pending = []
    class DeferredStore(DjangoBuildJobStore):
        def commit_build_results(self, **kwargs):
            pending.append(kwargs)
            questions = kwargs["questions"]
            return (
                sum(1 for question in questions if question.status == "active"),
                sum(1 for question in questions if question.status == "needs_review"),
            )
    for _ in range(2):
        upload(teacher)
        build(store=DeferredStore())
    assert len(pending) == 2
    gate = Barrier(2)
    def commit(args):
        close_old_connections()
        try:
            gate.wait(timeout=10)
            DjangoBuildJobStore().commit_build_results(**args)
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(commit, args) for args in pending]
        for future in futures:
            future.result(timeout=30)
    assert db.BuildJob.objects.filter(status="succeeded").count() == 2
    assert_duplicate()


@pytest.mark.django_db(transaction=True)
def test_old_attempt_and_evidence_survive_reupload(setup):
    teacher, student = setup
    upload(teacher); build()
    original = rows().get(status="active")
    snapshot = (original.stem, original.answer, original.evidence,
                list(original.options.values_list("option_id", "text", "why_wrong")))
    response = student.post(f"/student/classes/cls_01/questions/{original.pk}/submit/",
                            {"selected_option": "A", "attempt_id": "before-reupload", "latency_s": "1"})
    assert response.status_code == 200
    upload(teacher); build()
    original.refresh_from_db()
    assert db.Attempt.objects.get(pk="before-reupload").question_id == original.pk
    assert (original.stem, original.answer, original.evidence,
            list(original.options.values_list("option_id", "text", "why_wrong"))) == snapshot
    history = student.get("/student/classes/cls_01/history/")
    assert history.status_code == 200
    assert STEM in history.content.decode()
    assert_duplicate()


@pytest.mark.django_db(transaction=True)
def test_conflicting_answer_requires_review(setup):
    teacher, _ = setup
    upload(teacher); build()
    original = rows().get(status="active")
    snapshot = (original.stem, original.answer, original.evidence)
    job = upload(teacher); build(answer="B")
    job.refresh_from_db()
    assert job.diagnostics["fr13"]["conflicts"] == 1
    original.refresh_from_db()
    assert (original.stem, original.answer, original.evidence) == snapshot
    assert rows().filter(status="active").count() == 1
    conflict = rows().get(status="needs_review")
    assert "冲突" in conflict.decision_reason



@pytest.mark.django_db(transaction=True)
def test_rejected_original_allows_new_publication(setup):
    teacher, _ = setup
    upload(teacher); build()
    old = rows().get(status="active")
    response = teacher.post(f"/teacher/classes/cls_01/questions/{old.pk}/review/", {"decision": "rejected"})
    assert response.status_code in (200, 302)
    old.refresh_from_db()
    assert old.status == "rejected"
    upload(teacher); build()
    new = rows().get(status="active")
    assert new.pk != old.pk and new.stem == old.stem
    assert db.QuestionReview.objects.filter(question=old, decision="rejected").exists()


@pytest.mark.django_db(transaction=True)
def test_same_answer_different_valid_evidence_requires_review(setup):
    teacher, _ = setup
    upload(teacher); build()
    original = rows().get(status="active")
    upload(teacher); build(evidence="low training error")
    assert rows().filter(status="active").count() == 1
    candidate = rows().get(status="needs_review")
    assert candidate.answer == original.answer
    assert candidate.evidence["quote"] != original.evidence["quote"]
    assert "冲突" in candidate.decision_reason


@pytest.mark.django_db(transaction=True)
def test_build_diagnostics_identify_duplicate_and_original(setup):
    teacher, _ = setup
    first_job = upload(teacher); build()
    original = rows().get(status="active")
    second_job = upload(teacher); build()
    second_job.refresh_from_db()
    duplicate = rows().get(status="rejected")
    decisions = second_job.diagnostics["publication"]
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision["candidate_id"] and decision["fingerprint"]
    assert second_job.diagnostics["run_id"]
    assert second_job.diagnostics["extraction"]["candidate_decisions"]
    assert any(item["candidate_id"] == decision["candidate_id"] and item.get("passed")
               for item in second_job.diagnostics["a2_decisions"])
    assert decision["question_id"] == duplicate.pk
    assert decision["prior_id"] == original.pk
    assert decision["status"] == "rejected"
    assert decision["reason"] == duplicate.decision_reason and "重复" in decision["reason"]
    assert first_job.document_id != second_job.document_id
    assert second_job.active_question_count == 0
    assert second_job.status == "succeeded"
    assert second_job.diagnostics["fr13"] == {"duplicates": 1, "conflicts": 0, "skipped": 0}
    page = teacher.get(f"/teacher/classes/cls_01/jobs/{second_job.pk}/").content.decode()
    assert "重复拦截 1" in page and "冲突转待复核 0" in page and "跳过 0" in page
