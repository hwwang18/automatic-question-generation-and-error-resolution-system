"""R2 复习计划与空复盘验收。"""

from datetime import timedelta

from tests.support import post_and_wait
import pytest
from django.utils import timezone

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db
from app.modules.resolver import review_service
from app.services.publication import set_publication
from app.services.review_plan import active_plan
from app.ui import student
from tests.support import question_payload
from tests.test_student_flow import course


SCOPE = {"student_id": "s01", "class_id": "cls_01"}
BASE = "/student/classes/cls_01/"


@pytest.fixture(autouse=True)
def fast_login(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def submit(service, identifier, answer="B", q_id="Q07", assignment=None):
    return service.handle_submission(**SCOPE, attempt_id=identifier, q_id=q_id,
        selected_option=answer, latency_s=1, variant_assignment_id=assignment)


def document(document_id="doc_01"):
    doc = db.Document.objects.create(document_id=document_id, classroom_id="cls_01",
        course_id="c1", file_type="pdf", version=1, original_name=f"{document_id}.pdf",
        stored_path=f"{document_id}.pdf", file_size=20, uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证", norm_text="训练与验证")
    return doc


def add_wrong(course, index, document_id="doc_01"):
    evidence = dict(course.evidence, document_id=document_id)
    kp = db.KnowledgePoint.objects.create(kp_id=f"kp{index}", course_id="c1",
        classroom_id="cls_01", title=f"知识点 {index}", summary=course.kp.summary,
        sources=[evidence])
    question = db.Question.objects.create(q_id=f"q{index}", kp=kp, evidence=evidence,
        stem=f"题目 {index}", answer="A", difficulty=0.5)
    db.QuestionOption.objects.bulk_create([
        db.QuestionOption(question=question, option_id=opt.option_id,
            text=opt.text, why_wrong=opt.why_wrong, order=opt.order)
        for opt in course.options.all()
    ])
    attempt = db.Attempt.objects.create(attempt_id=f"a{index}", student_id="s01",
        classroom_id="cls_01", question=question, answer="B", is_correct=False,
        created_at=timezone.now())
    wrong = db.WrongItem.objects.create(wrong_id=f"w{index}", student_id="s01",
        classroom_id="cls_01", kp=kp, state="PENDING",
        first_wrong_at=attempt.created_at, last_event_at=attempt.created_at)
    db.WrongItemSource.objects.create(wrong=wrong, attempt=attempt, cycle_no=1)
    return wrong


def test_plan_budget_and_publication_invalidation(course):
    document()
    document("second")
    for index in range(30):
        add_wrong(course, index, document_id="doc_01" if index % 2 else "second")
    _, plan = review_service.build_student_review(**SCOPE)
    tasks = db.ReviewTask.objects.filter(plan_id=plan.plan_id)
    assert tasks.count() == sum(round.count for round in plan.rounds) == 20
    assert tasks.filter(document_id="doc_01").exists()
    set_publication("cls_01", "doc_01", False)
    assert not tasks.filter(document_id="doc_01").exclude(status="invalid").exists()
    assert tasks.filter(document_id="second", status="pending").exists()
    set_publication("cls_01", "doc_01", True)
    assert not tasks.filter(document_id="doc_01", status="pending").exists()


def test_task_start_duplicate_submit_and_resume(course, client, monkeypatch):
    document()
    llm = MockLLM(responses={"A2": {"question": question_payload(
        stem="复习时怎样判断另一组数据的模型表现？", quote="训练与验证")}})
    service = DefaultSubmissionOrchestrator(llm=llm)
    monkeypatch.setattr(student, "submission_orchestrator", service)
    submit(service, "initial")
    _, plan = review_service.build_student_review(**SCOPE)
    tasks = db.ReviewTask.objects.filter(plan_id=plan.plan_id)
    first = tasks.first()
    client.force_login(db.User.objects.get(pk="s01"))
    endpoint = BASE + f"review/tasks/{first.pk}/start/"
    started = post_and_wait(client, endpoint)
    assert started.status_code == 302
    assert post_and_wait(client, endpoint).url == started.url
    first.refresh_from_db()
    assert db.VariantAssignment.objects.count() == 1
    variant = first.assignment
    assert submit(service, "resolved", "A", variant.question_id, variant.pk).grade.attempt.is_correct
    assert submit(service, "resolved", "A", variant.question_id, variant.pk).grade.is_duplicate
    assert tasks.filter(status="completed", completed_attempt_id="resolved").count() == 1
    assert tasks.filter(status="skipped").count() == 2
    client.logout()
    client.force_login(db.User.objects.get(pk="s01"))
    assert "剩余 0 题" in client.get(BASE + "review/").content.decode()
    submit(service, "reopen")
    assert post_and_wait(client, endpoint).status_code == 409


def test_review_reuse_and_independent_replan(course, client):
    assert review_service.build_student_review(**SCOPE) == (None, None)
    assert not db.ReviewPlan.objects.exists() and not db.ReviewReport.objects.exists()
    submit(DefaultSubmissionOrchestrator(), "wrong")
    report, plan = review_service.build_student_review(**SCOPE)
    for _ in range(10):
        repeated, unchanged = review_service.build_student_review(**SCOPE)
        assert (repeated.report_id, unchanged.plan_id) == (report.report_id, plan.plan_id)
    assert db.ReviewReport.objects.count() == db.ReviewPlan.objects.count() == 1
    client.force_login(db.User.objects.get(pk="s01"))
    assert client.post(BASE + "review/replan/").status_code == 302
    assert active_plan("s01", "cls_01").pk != plan.plan_id
    assert db.ReviewReport.objects.count() == 1
    assert not db.ReviewTask.objects.filter(plan_id=plan.plan_id, status="pending").exists()


def test_reopen_rejects_unconsumed_old_round_task(course, client, monkeypatch):
    document()
    wrong = add_wrong(course, 1)
    wrong.state = "RESOLVED"
    wrong.resolved_at = timezone.now()
    wrong.save(update_fields=["state", "resolved_at"])
    _, plan = review_service.build_student_review(**SCOPE)
    task = db.ReviewTask.objects.get(plan_id=plan.plan_id, round_no=2)
    llm = MockLLM(responses={"A2": {"question": question_payload(
        stem="巩固时怎样判断另一组数据的模型表现？", quote="训练与验证")}})
    service = DefaultSubmissionOrchestrator(llm=llm)
    monkeypatch.setattr(student, "submission_orchestrator", service)
    client.force_login(db.User.objects.get(pk="s01"))
    endpoint = BASE + f"review/tasks/{task.pk}/start/"
    assert post_and_wait(client, endpoint).status_code == 302
    task.refresh_from_db()
    submit(service, "new-cycle", q_id="q1")
    task.refresh_from_db()
    assert task.status == "invalid"
    assert post_and_wait(client, endpoint).status_code == 409
    variant = task.assignment
    response = client.post(BASE + f"questions/{variant.question_id}/submit/", {
        "attempt_id": "late", "selected_option": "A", "variant_assignment_id": variant.pk,
    })
    assert response.status_code in (404, 409)
    assert not db.Attempt.objects.filter(pk="late").exists()
    wrong.refresh_from_db()
    assert (wrong.cycle_no, wrong.state) == (2, "PENDING")


@pytest.fixture
def revisit_case(course, client, settings):
    document()
    wrong = add_wrong(course, 1)
    now = timezone.now()
    wrong.state = "RESOLVED"
    wrong.resolved_at = now
    wrong.save(update_fields=["state", "resolved_at"])
    settings.REVIEW_REVISIT_DAYS = 2
    _, plan = review_service.build_student_review(**SCOPE)
    task = db.ReviewTask.objects.get(plan_id=plan.plan_id, round_no=3)
    assert task.available_at == now + timedelta(days=2)
    client.force_login(db.User.objects.get(pk="s01"))
    endpoint = BASE + f"review/tasks/{task.pk}/start/"
    previous = db.ReviewTask.objects.get(plan_id=plan.plan_id, round_no=2)
    return task, previous, endpoint


def test_due_revisit_waits_for_previous_round(revisit_case, client, monkeypatch):
    task, previous, endpoint = revisit_case
    monkeypatch.setattr(timezone, "now", lambda: task.available_at - timedelta(seconds=1))
    assert post_and_wait(client, endpoint).status_code == 409
    monkeypatch.setattr(timezone, "now", lambda: task.available_at)
    assert previous.status == "pending"
    assert post_and_wait(client, endpoint).status_code == 409
    assert not db.OnlineJob.objects.exists()
    assert not db.VariantAssignment.objects.exists()


def test_revisit_opens_at_boundary(revisit_case, client, monkeypatch):
    task, previous, endpoint = revisit_case
    llm = MockLLM(responses={"A2": {"question": question_payload(
        stem="回访时怎样判断另一组数据的模型表现？", quote="训练与验证")}})
    monkeypatch.setattr(student, "submission_orchestrator", DefaultSubmissionOrchestrator(llm=llm))
    assert post_and_wait(client, BASE + f"review/tasks/{previous.pk}/start/").status_code == 302
    previous.refresh_from_db()
    assert previous.assignment_id and previous.round_no == 2
    assert db.VariantAssignment.objects.count() == 1
    submit(student.submission_orchestrator, "previous", "A",
           previous.assignment.question_id, previous.assignment_id)
    previous.refresh_from_db()
    assert previous.status == "completed"
    # With the prerequisite satisfied, time must independently block the revisit.
    monkeypatch.setattr(timezone, "now", lambda: task.available_at - timedelta(seconds=1))
    assert post_and_wait(client, endpoint).status_code == 409
    assert not db.OnlineJob.objects.filter(review_task=task).exists()
    assert db.VariantAssignment.objects.count() == 1
    monkeypatch.setattr(timezone, "now", lambda: task.available_at)
    llm.responses["A2"] = {"question": question_payload(
        stem="隔一段时间再次验证时，如何识别模型表现的差异？", quote="训练与验证")}
    started = post_and_wait(client, endpoint)
    assert started.status_code == 302
    assert post_and_wait(client, endpoint).url == started.url
    task.refresh_from_db()
    assert task.round_no == 3 and task.assignment_id != previous.assignment_id
    assert db.OnlineJob.objects.get(review_task=task).assignment_id == task.assignment_id
    assert db.VariantAssignment.objects.filter(consumed=False, revoked=False).get() == task.assignment
    assert db.VariantAssignment.objects.count() == 2


def test_resume_after_five_tasks_and_competing_start(course, client, monkeypatch):
    document()
    for index in range(6):
        wrong = add_wrong(course, index)
        wrong.max_variants = 1
        wrong.save(update_fields=["max_variants"])
    _, plan = review_service.build_student_review(**SCOPE)
    tasks = list(db.ReviewTask.objects.filter(plan_id=plan.plan_id))
    assert len(tasks) == 6
    endpoint = BASE + f"review/tasks/{tasks[0].pk}/start/"
    client.force_login(db.User.objects.get(pk="s01"))
    second_client = type(client)()
    second_client.force_login(db.User.objects.get(pk="s01"))

    class Author:
        calls = 0

        def generate_variant(self, kp, blocks, original, axis, seen, **kwargs):
            self.calls += 1
            if self.calls == 1:
                competing = second_client.post(endpoint)
                assert competing.status_code == 202
                assert db.OnlineJob.objects.filter(status="running").count() == 1
            return original.model_copy(update={"q_id": f"variant-{self.calls}",
                "variant_of": original.q_id, "variant_axis": axis,
                "stem": f"新的应用情境 {self.calls}"})

    author = Author()
    service = DefaultSubmissionOrchestrator(llm=MockLLM(), author=author)
    monkeypatch.setattr(student, "submission_orchestrator", service)
    for index, task in enumerate(tasks[:5]):
        assert post_and_wait(client, BASE + f"review/tasks/{task.pk}/start/").status_code == 302
        task.refresh_from_db()
        submit(service, f"done-{index}", "A", task.assignment.question_id, task.assignment_id)
    assert author.calls == 5
    client.logout()
    client.force_login(db.User.objects.get(pk="s01"))
    assert "剩余 1 题" in client.get(BASE + "review/").content.decode()
    assert post_and_wait(client, BASE + f"review/tasks/{tasks[5].pk}/start/").status_code == 302


@pytest.mark.django_db(transaction=True)
def test_legacy_report_and_plan_survive_migration():
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    old = [("db", "0004_document_publication")]
    new = MigrationExecutor(connection).loader.graph.leaf_nodes("db")
    executor = MigrationExecutor(connection)
    executor.migrate(old)
    try:
        historical = executor.loader.project_state(old).apps
        historical.get_model("db", "User").objects.create(id="legacy-teacher",
            username="legacy-teacher", role="teacher")
        historical.get_model("db", "User").objects.create(id="legacy-student",
            username="legacy-student", role="student")
        historical.get_model("db", "Course").objects.create(id="legacy-course", name="原课程")
        historical.get_model("db", "Classroom").objects.create(class_id="legacy-class",
            name="原班级", course_id="legacy-course", teacher_id="legacy-teacher")
        report = historical.get_model("db", "ReviewReport").objects.create(
            report_id="legacy-report", classroom_id="legacy-class", course_id="legacy-course",
            student_id="legacy-student", generated_at=timezone.now(),
            summary={"attempts": 5}, narrative_md="旧报告")
        rounds = [{"round": 1, "goal": "旧建议", "count": 3}]
        historical.get_model("db", "ReviewPlan").objects.create(plan_id="legacy-plan",
            classroom_id="legacy-class", student_id="legacy-student", report=report,
            rounds=rounds, estimate_min=6)
    finally:
        MigrationExecutor(connection).migrate(new)
    plan = db.ReviewPlan.objects.get()
    assert plan.report.narrative_md == "旧报告" and plan.report.summary == {"attempts": 5}
    assert plan.rounds == rounds and plan.estimate_min == 6
    assert not plan.executable and not plan.tasks.exists()
