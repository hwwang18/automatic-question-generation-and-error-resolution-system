"""R5 / P0-03: 可复算评测、执行批次和候选证据。"""
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from types import SimpleNamespace

import httpx
from django.core.management import call_command
from django.test import Client
from django.utils import timezone as dj_timezone
import pytest

from app.core.budget import PromptBudget
from app.core.llm import DeepSeekClient, MockLLM
from app.core.schemas import ExtractionMetrics
from app.core.trace import JsonlTraceLogger
from app.db import models as db
from app.worker.runner import (
    BuildJobTask,
    DjangoBuildJobStore,
    _scoped_id,
    build_default_worker,
)


UTC = timezone.utc
T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
START = "2026-01-01T09:59:00+00:00"


@pytest.fixture(autouse=True)
def isolated_runtime(settings, tmp_path):
    settings.TRACE_DIR = tmp_path / "trace"
    settings.COURSEWARE_ROOT = tmp_path / "courseware"


def make_world(class_name="class-a", student_name="student-a", *, course=None):
    teacher = db.User.objects.create_user(
        username=f"teacher-{class_name}", password="MetricFixture!91", role="teacher"
    )
    student = db.User.objects.create_user(
        username=student_name, password="MetricFixture!91", role="student"
    )
    course = course or db.Course.objects.create(id=f"course-{class_name}", name="course")
    classroom = db.Classroom.objects.create(
        class_id=class_name, course=course, name=class_name, teacher=teacher
    )
    db.ClassMembership.objects.create(classroom=classroom, student=student)
    document = db.Document.objects.create(
        document_id=f"doc-{class_name}", classroom=classroom, course=course,
        file_type="pptx", version=1, original_name="lesson.pptx",
        stored_path="/tmp/lesson.pptx", uploaded_by=teacher,
    )
    job = db.BuildJob.objects.create(
        job_id=f"job-{class_name}", document=document,
        classroom=classroom, course=course,
    )
    return SimpleNamespace(
        teacher=teacher, student=student, course=course, classroom=classroom,
        doc=document, job=job,
    )


def make_kp(world, *, kp_id="kp-1"):
    return db.KnowledgePoint.objects.create(
        kp_id=kp_id, course=world.course, classroom=world.classroom,
        title="kp", summary="summary", sources=[{
            "document_id": world.doc.document_id, "page": 1, "block_id": "p1-b1",
            "start": 0, "end": 1, "quote": "q", "match": "exact",
        }],
    )


def make_question(world, kp, *, q_id="q-1"):
    return db.Question.objects.create(
        q_id=q_id, kp=kp, stem=f"stem {q_id}", answer="A", status="active",
        evidence={
            "document_id": world.doc.document_id, "page": 1,
            "block_id": "p1-b1", "start": 0, "end": 1, "quote": "q",
            "match": "exact",
        },
    )


def make_attempt(world, question, *, attempt_id, correct=True, at=T0 + timedelta(seconds=1)):
    return db.Attempt.objects.create(
        attempt_id=attempt_id, student=world.student, classroom=world.classroom,
        question=question, answer="A" if correct else "B",
        is_correct=correct, created_at=at,
    )


def make_wrong_item(world, kp, *, wrong_id="wrong-1", first=T0):
    return db.WrongItem.objects.create(
        wrong_id=wrong_id, student=world.student, classroom=world.classroom,
        kp=kp, state="PENDING", cycle_no=1,
        first_wrong_at=first, last_event_at=first,
    )


def add_event(world, item, kind, cycle, at):
    return db.WrongEvent.objects.create(
        wrong=item, type=kind, cycle_no=cycle, at=at,
    )


def make_execution(job, run_id, *, status="succeeded", diagnostics=None, target=0):
    now = dj_timezone.now()
    return db.BuildExecution.objects.create(
        run_id=run_id, job=job, run_token=f"token-{run_id}",
        status=status, target_question_count=target,
        diagnostics=diagnostics or {},
        started_at=now,
        finished_at=now if status in {"succeeded", "failed", "cancelled"} else None,
    )


def run_student(world, *, cutoff, **extra):
    out = StringIO()
    call_command(
        "evaluate_course",
        class_id=world.classroom.class_id,
        accounts=world.student.username,
        start=START,
        cutoff=cutoff.isoformat(),
        no_history_declared=True,
        stdout=out,
        **extra,
    )
    return json.loads(out.getvalue())


def run_build(*, job_id=None, run_id=None, trace_dir=None):
    out = StringIO()
    options = {}
    if job_id is not None:
        options["job_id"] = job_id
    if run_id is not None:
        options["run_id"] = run_id
    if trace_dir is not None:
        options["trace_dir"] = str(trace_dir)
    call_command("evaluate_course", stdout=out, **options)
    return json.loads(out.getvalue())


def assert_ratio(metric, numerator, denominator, value=None):
    assert metric["numerator"] == numerator
    assert metric["denominator"] == denominator
    if numerator is None or denominator is None:
        assert metric["status"] == "未评测"
        assert metric["value"] is None
    elif denominator == 0:
        assert metric["status"] == "未评测" and metric["value"] is None
    else:
        assert metric["status"] == "已评测"
        assert metric["value"] == pytest.approx(
            value if value is not None else numerator / denominator
        )


@pytest.mark.django_db
def test_citation_metrics_by_execution_batch():
    world = make_world()
    execution = make_execution(
        world.job, "run-citations",
        diagnostics={"extraction": {
            "exact_count": 70, "normalized_count": 20,
            "fuzzy_count": 5, "failed_quote_count": 5,
            "candidate_decisions": [],
        }},
    )
    report = run_build(run_id=execution.run_id)
    citation = report["build"]["executions"][0]["citation"]
    assert citation["status"] == "已评测"
    assert citation["candidate_count"] == 100
    assert_ratio(citation["exact"], 70, 100)
    assert_ratio(citation["normalized"], 20, 100)
    assert_ratio(citation["fuzzy"], 5, 100)
    assert_ratio(citation["missed"], 5, 100)
    assert_ratio(citation["available"], 90, 100)
    assert report["build"]["executions"][0]["trace"]["status"] == "未评测"


@pytest.mark.django_db
def test_question_regeneration_and_final_valid_metrics():
    world = make_world()
    decisions = [
        {"kp_id": "kp-1", "candidate_id": f"first-{i}", "round": 1,
         "passed": i < 40, "reason": "" if i < 40 else "Q2"}
        for i in range(50)
    ] + [
        {"kp_id": "kp-1", "candidate_id": f"second-{i}", "round": 2,
         "passed": i < 8, "reason": "" if i < 8 else "Q2"}
        for i in range(10)
    ]
    execution = make_execution(
        world.job, "run-questions", target=50,
        diagnostics={"a2_decisions": decisions},
    )
    report = run_build(run_id=execution.run_id)
    questions = report["build"]["executions"][0]["questions"]
    assert questions["status"] == "已评测"
    assert questions["target"] == 50
    assert_ratio(questions["first_pass"], 40, 50)
    assert_ratio(questions["regeneration"], 8, 10)
    assert_ratio(questions["final_valid"], 48, 50)
    assert questions["needs_review"] == 2
    assert questions["regenerated_candidates"] == 10


@pytest.mark.django_db
def test_cutoff_replays_pending_resolved_and_reopened_item():
    world = make_world()
    kp = make_kp(world)
    item = make_wrong_item(world, kp)
    add_event(world, item, "OPEN", 1, T0)
    add_event(world, item, "RESOLVED", 1, T0 + timedelta(minutes=5))
    add_event(world, item, "REOPEN", 2, T0 + timedelta(minutes=10))
    expected = [
        (T0 + timedelta(minutes=3), "PENDING", 0),
        (T0 + timedelta(minutes=8), "RESOLVED", 1),
        (T0 + timedelta(minutes=11), "PENDING", 0),
    ]
    for cutoff, active_state, resolved_count in expected:
        report = run_student(world, cutoff=cutoff)
        assert report["wrong_items"] == 1
        assert report["state_distribution"][active_state]["numerator"] == 1
        assert report["state_distribution"]["RESOLVED"]["numerator"] == resolved_count


@pytest.mark.django_db
def test_zero_denominators_are_not_reported_as_zero_percent():
    world = make_world()
    execution = make_execution(
        world.job, "run-empty", target=1,
        diagnostics={
            "extraction": {
                "exact_count": 1, "normalized_count": 0,
                "fuzzy_count": 0, "failed_quote_count": 0,
            },
            "a2_decisions": [
                {"kp_id": "kp-1", "candidate_id": "c1", "round": 1, "passed": True}
            ],
        },
    )
    report = run_student(
        world, cutoff=T0 + timedelta(minutes=30), job_id=execution.job_id
    )
    assert report["attempts"]["total"] == 0
    for state in ("PENDING", "RESOLVED", "STUBBORN", "BLOCKED"):
        metric = report["state_distribution"][state]
        assert metric["denominator"] == 0
        assert metric["value"] is None and metric["status"] == "未评测"
    assert report["average_resolution_questions"]["status"] == "未评测"
    assert report["revisit_wrong_rate"]["status"] == "未评测"
    questions = report["build"]["executions"][0]["questions"]
    assert questions["regeneration"]["denominator"] == 0
    assert questions["regeneration"]["status"] == "未评测"
    assert_ratio(questions["first_pass"], 1, 1)
    assert_ratio(questions["final_valid"], 1, 1)


@pytest.mark.django_db
def test_legacy_batch_marks_missing_evidence_but_keeps_attempts():
    world = make_world()
    kp = make_kp(world)
    question = make_question(world, kp)
    make_attempt(world, question, attempt_id="legacy-attempt", correct=True)
    db.BuildJob.objects.filter(pk=world.job.pk).update(
        status="failed",
        diagnostics={
            "run_id": "legacy-run",
            "failure": {"stage": "authoring", "message": "legacy failure"},
        },
    )
    assert not db.BuildExecution.objects.filter(job=world.job).exists()
    report = run_student(
        world, cutoff=T0 + timedelta(minutes=30), job_id=world.job.pk
    )
    assert report["attempts"] == {"total": 1, "correct": 1, "incorrect": 0}
    entry = report["build"]["executions"][0]
    assert entry["legacy"] is True
    assert entry["citation"]["status"] == "未评测"
    assert any("extraction" in field for field in entry["citation"]["missing_fields"])
    assert entry["questions"]["status"] == "未评测"
    assert "a2_decisions" in entry["questions"]["missing_fields"]


@pytest.mark.django_db
def test_job_execution_history_and_failure_rate():
    world = make_world()
    first = make_execution(
        world.job, "run-failed", status="failed",
        diagnostics={"failure": {"stage": "authoring", "message": "first"}},
    )
    second = make_execution(
        world.job, "run-succeeded", status="succeeded",
        diagnostics={"extraction": {
            "exact_count": 1, "normalized_count": 0,
            "fuzzy_count": 0, "failed_quote_count": 0,
        }},
    )
    make_execution(world.job, "run-cancelled", status="cancelled")
    make_execution(world.job, "run-interrupted", status="interrupted")
    report = run_build(job_id=world.job.pk)
    executions = report["build"]["executions"]
    assert {entry["run_id"] for entry in executions} == {
        first.run_id, second.run_id, "run-cancelled", "run-interrupted",
    }
    assert {entry["status"] for entry in executions} == {
        "failed", "succeeded", "cancelled", "interrupted",
    }
    summary = report["build"]["summary"]["executions"]
    assert summary["total"] == 4 and summary["terminal"] == 2
    assert summary["failed"] == 1 and summary["succeeded"] == 1
    assert summary["cancelled"] == 1 and summary["interrupted"] == 1
    assert_ratio(summary["failure"], 1, 2)
    failed_entry = next(entry for entry in executions if entry["status"] == "failed")
    assert failed_entry["questions"]["status"] == "未评测"
    assert "target_question_count" in failed_entry["questions"]["missing_fields"]


@pytest.mark.django_db
def test_repeated_evaluation_is_deterministic_and_read_only():
    world = make_world()
    kp = make_kp(world)
    item = make_wrong_item(world, kp)
    add_event(world, item, "OPEN", 1, T0)
    add_event(world, item, "RESOLVED", 1, T0 + timedelta(minutes=1))
    execution = make_execution(
        world.job, "run-repeat", target=1,
        diagnostics={
            "extraction": {
                "exact_count": 1, "normalized_count": 0,
                "fuzzy_count": 0, "failed_quote_count": 0,
            },
            "a2_decisions": [
                {"kp_id": "kp-1", "candidate_id": "c1", "round": 1, "passed": True}
            ],
        },
    )
    models = (db.Attempt, db.WrongItem, db.WrongEvent, db.BuildJob,
              db.BuildExecution, db.Question)
    before = {model.__name__: model.objects.count() for model in models}
    first = run_student(
        world, cutoff=T0 + timedelta(minutes=30), job_id=execution.job_id
    )
    second = run_student(
        world, cutoff=T0 + timedelta(minutes=30), job_id=execution.job_id
    )
    assert first == second
    assert {model.__name__: model.objects.count() for model in models} == before


@pytest.mark.django_db
def test_class_scoped_evaluation_keeps_attempts_and_batches_apart():
    shared_course = db.Course.objects.create(id="shared-course", name="shared")
    first = make_world("class-a", "student-a", course=shared_course)
    second = make_world("class-b", "student-b", course=shared_course)
    kp_a = make_kp(first, kp_id="kp-a")
    question_a = make_question(first, kp_a, q_id="q-a")
    make_attempt(first, question_a, attempt_id="a-1", correct=True)
    make_attempt(first, question_a, attempt_id="a-2", correct=True)
    kp_b = make_kp(second, kp_id="kp-b")
    question_b = make_question(second, kp_b, q_id="q-b")
    make_attempt(second, question_b, attempt_id="b-1", correct=False)
    make_attempt(second, question_b, attempt_id="b-2", correct=False)
    make_attempt(second, question_b, attempt_id="b-3", correct=False)
    make_wrong_item(second, kp_b, wrong_id="wrong-b")
    run_a = make_execution(first.job, "run-a", target=1)
    run_b = make_execution(second.job, "run-b", target=1)
    report_a = run_student(first, cutoff=T0 + timedelta(minutes=30), job_id=run_a.job_id)
    report_b = run_student(second, cutoff=T0 + timedelta(minutes=30), job_id=run_b.job_id)
    assert report_a["attempts"] == {"total": 2, "correct": 2, "incorrect": 0}
    assert report_b["attempts"] == {"total": 3, "correct": 0, "incorrect": 3}
    assert [entry["run_id"] for entry in report_a["build"]["executions"]] == ["run-a"]
    assert [entry["run_id"] for entry in report_b["build"]["executions"]] == ["run-b"]


@pytest.mark.django_db
def test_network_retry_is_not_a_new_business_candidate(tmp_path):
    world = make_world()
    execution = make_execution(
        world.job, "run-retry", target=1,
        diagnostics={"a2_decisions": [
            {"kp_id": "kp-1", "candidate_id": "c1", "round": 1, "passed": True}
        ]},
    )
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, request=request)
        body = {"choices": [{"message": {"content": json.dumps({"questions": []})}}],
                "usage": {"total_tokens": 3}}
        return httpx.Response(200, json=body, request=request)

    trace_dir = tmp_path / "trace"
    logger = JsonlTraceLogger(trace_dir / "trace.jsonl")
    with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handler)) as http:
        client = DeepSeekClient(
            api_key="test", base_url="https://example.test", trace=logger,
            http_client=http, sleep=lambda _: None, max_retries=1,
            budget=PromptBudget(),
        )
        assert client.generate_json(
            module="A2", prompt_version="A2_v2", system_prompt="s",
            user_prompt="u", run_id=execution.run_id + "_kp-1",
        ) == {"questions": []}
    assert calls["n"] == 2
    report = run_build(run_id=execution.run_id, trace_dir=trace_dir)
    entry = report["build"]["executions"][0]
    assert entry["trace"]["status"] == "已评测"
    assert entry["trace"]["model_requests"] == 2
    assert entry["trace"]["network_retries"] == 1
    questions = entry["questions"]
    assert questions["first_candidates"] == 1
    assert_ratio(questions["first_pass"], 1, 1)
    assert questions["regenerated_candidates"] == 0


@pytest.mark.django_db
def test_reopened_and_resolved_again_item_counts_once():
    world = make_world()
    kp = make_kp(world)
    item = make_wrong_item(world, kp)
    for kind, cycle, minute in (
        ("OPEN", 1, 0), ("RESOLVED", 1, 5),
        ("REOPEN", 2, 10), ("RESOLVED", 2, 20),
    ):
        add_event(world, item, kind, cycle, T0 + timedelta(minutes=minute))
    report = run_student(world, cutoff=T0 + timedelta(minutes=30))
    assert report["wrong_items"] == 1
    assert_ratio(report["state_distribution"]["RESOLVED"], 1, 1)
    assert db.WrongEvent.objects.filter(wrong=item).count() == 4


@pytest.mark.django_db
def test_store_records_execution_and_links_questions(kp, question):
    world = make_world()
    store = DjangoBuildJobStore()
    task = store.claim_next_queued_job()
    assert task is not None
    run_id = f"{task.job_id}_{task.run_token[:12]}"
    execution = db.BuildExecution.objects.get(run_id=run_id)
    assert execution.status == "running" and execution.job_id == task.job_id
    metrics = ExtractionMetrics(document_id=world.doc.document_id, exact_count=1)
    store.update_job_progress(
        task.job_id, status="running", progress_stage="extracting",
        run_token=task.run_token,
        diagnostics={"run_id": run_id, "extraction": metrics.model_dump(mode="json"),
                     "target_question_count": 1},
    )
    execution.refresh_from_db()
    assert execution.target_question_count == 1
    assert execution.diagnostics["extraction"]["exact_count"] == 1
    kp2 = kp.model_copy(update={
        "kp_id": "K01", "course_id": world.course.id, "class_id": world.classroom.class_id
    })
    question2 = question.model_copy(update={"q_id": "Q01", "kp_id": "K01"})
    store.commit_build_results(
        job_id=task.job_id, document_id=world.doc.document_id,
        kps=[kp2], questions=[question2], metrics=metrics, run_token=task.run_token,
    )
    execution.refresh_from_db()
    assert execution.status == "succeeded" and execution.finished_at is not None
    assert execution.diagnostics["publication"]
    stored = db.Question.objects.get(
        pk=_scoped_id("q", world.doc.document_id, "Q01")
    )
    assert stored.build_execution_id == execution.run_id


@pytest.mark.django_db
def test_store_keeps_failed_and_retried_executions(kp, question):
    world = make_world()
    store = DjangoBuildJobStore()
    first_task = store.claim_next_queued_job()
    first_run = f"{first_task.job_id}_{first_task.run_token[:12]}"
    store.update_job_progress(
        first_task.job_id, status="failed", progress_stage="failed",
        error_message="boom", run_token=first_task.run_token,
        diagnostics={"a2_decisions": [], "failure": {"stage": "authoring", "message": "boom"}},
    )
    failed = db.BuildExecution.objects.get(run_id=first_run)
    assert failed.status == "failed"
    assert failed.failure_stage == "authoring" and failed.failure_message == "boom"
    db.BuildJob.objects.filter(pk=first_task.job_id).update(status="queued", run_token="")
    second_task = store.claim_next_queued_job()
    assert second_task is not None and second_task.run_token != first_task.run_token
    second_run = f"{second_task.job_id}_{second_task.run_token[:12]}"
    kp2 = kp.model_copy(update={
        "kp_id": "K01", "course_id": world.course.id, "class_id": world.classroom.class_id
    })
    question2 = question.model_copy(update={"q_id": "Q01", "kp_id": "K01"})
    metrics = ExtractionMetrics(document_id=world.doc.document_id, exact_count=1)
    store.commit_build_results(
        job_id=second_task.job_id, document_id=world.doc.document_id,
        kps=[kp2], questions=[question2], metrics=metrics, run_token=second_task.run_token,
    )
    executions = list(db.BuildExecution.objects.filter(job_id=world.job.pk)
                      .order_by("started_at", "run_id"))
    assert {row.run_id for row in executions} == {first_run, second_run}
    assert {row.status for row in executions} == {"failed", "succeeded"}
    assert failed.diagnostics["failure"]["message"] == "boom"


@pytest.mark.django_db
def test_disabling_publication_cancels_running_execution():
    from app.services.publication import set_publication

    world = make_world()
    store = DjangoBuildJobStore()
    task = store.claim_next_queued_job()
    run_id = f"{task.job_id}_{task.run_token[:12]}"
    set_publication(world.classroom.class_id, world.doc.document_id, False)
    execution = db.BuildExecution.objects.get(run_id=run_id)
    assert execution.status == "cancelled" and execution.finished_at is not None
    world.job.refresh_from_db()
    assert world.job.status == "interrupted"


@pytest.mark.django_db(transaction=True)
def test_full_build_persists_extraction_a2_and_publication(demo_mode, settings, tmp_path, monkeypatch):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.management import call_command as call
    from tests.test_course_pipeline import QUOTE, choice, content

    settings.COURSEWARE_ROOT = tmp_path / "courseware"
    settings.TRACE_DIR = tmp_path / "trace"
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    monkeypatch.setenv("LLM_MODE", "mock")
    call("seed_demo", stdout=StringIO())
    teacher = Client()
    teacher.force_login(db.User.objects.get(pk="t01"))
    response = teacher.post("/teacher/classes/cls_01/documents/", {
        "file": SimpleUploadedFile("lesson.pptx", content("pptx")),
    })
    assert response.status_code == 302
    job = db.BuildJob.objects.get()
    llm = MockLLM(responses={
        "A1": {"items": [{
            "title": "Overfitting", "summary": "Different errors",
            "quote": QUOTE, "difficulty": 0.5, "kind": "definition",
        }]},
        "A2": {"questions": [choice(
            "A model performs well in training but poorly on validation. What is this?"
        )]},
    })
    assert build_default_worker(llm=llm, max_workers=1).run_once()
    job.refresh_from_db()
    assert job.status == "succeeded", job.diagnostics
    execution = db.BuildExecution.objects.get(job=job)
    assert execution.status == "succeeded"
    assert execution.target_question_count == 3
    assert execution.diagnostics["extraction"]["candidate_decisions"]
    assert execution.diagnostics["a2_decisions"]
    assert execution.diagnostics["publication"]
    stored = db.Question.objects.get(status="active")
    assert stored.build_execution_id == execution.run_id
