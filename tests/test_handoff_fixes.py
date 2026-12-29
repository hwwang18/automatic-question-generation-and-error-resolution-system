"""CR-20261230-01，隔离回归。"""
from io import StringIO
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError

from app.core.budget import PromptBudget, request_metadata
from app.core.llm import MockLLM, PermanentLLMError
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db
from app.db.admin import ResetPasswordForm
from app.modules.author import DefaultQuestionAuthor, _A2_SYSTEM_PROMPT
from app.modules.resolver import review_service
from app.repositories.teacher import DjangoTeacherRepository
from app.services.publication import deactivate_document_questions
from app.services.review_plan import can_start, source_attempt
from app.worker import online
from app.worker.runner import CourseBuildWorker
from tests.support import question_payload
from tests.test_review_plan_execution import BASE, SCOPE, add_wrong, document
from tests.test_student_flow import course


@pytest.fixture(autouse=True)
def fast(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def test_seed_and_login(course, settings, client):
    classroom = db.Classroom.objects.get(pk="cls_01")
    classroom.teacher_id = "t02"
    classroom.save()
    classroom.students.remove("s01")
    output = StringIO()
    call_command("seed_demo", stdout=output)
    classroom.refresh_from_db()
    assert classroom.teacher_id == "t02" and not classroom.students.filter(pk="s01").exists()
    assert settings.DEMO_PASSWORD not in output.getvalue()
    for password in ("", "   ", "replace-with-a-strong-temporary-password", "short", "12345678"):
        with pytest.raises(CommandError):
            call_command("seed_demo", password=password)
    user = db.User.objects.get(pk="s01")
    user.set_password("")
    user.save()
    assert client.post("/login/", {"username": "s01", "password": ""}).status_code == 200
    assert "_auth_user_id" not in client.session
    settings.DEBUG = False
    with pytest.raises(CommandError):
        call_command("seed_demo", password="StrongExample!98")
    assert not client.login(username="t01", password=settings.DEMO_PASSWORD)
    for weak in ("", "Demo1234!", "replace-with-password", "12345678"):
        with pytest.raises(ValidationError):
            db.User.objects.create_superuser(username="unsafe", password=weak)
    assert not db.User.objects.filter(username="unsafe").exists()


def test_first_login_and_reset(course, client):
    client.force_login(db.User.objects.get(pk="t01"))
    initial = "FirstTemp!85"
    client.post("/teacher/register/", dict(username="fresh", display_name="新生",
                password1=initial, password2=initial, classroom="cls_01"))
    user = db.User.objects.get(username="fresh")
    assert user.must_change_password and initial not in user.password
    client.logout()
    url = "/password/change/"
    assert client.post("/login/", dict(username="fresh", password=initial, next=BASE)).url == url
    assert client.get(BASE).url == client.post("/admin/").url == url
    assert client.get(url).status_code == 200
    for password in (initial, "short", "Demo1234!", "password"):
        response = client.post(url, dict(old_password=initial, new_password1=password, new_password2=password))
        assert response.status_code == 200 and initial.encode() not in response.content
    new = "Unique!Next42"
    assert client.post(url, dict(old_password=initial, new_password1=new, new_password2=new)).status_code == 302
    user.refresh_from_db()
    assert not user.must_change_password and not user.check_password(initial)
    assert client.session["_auth_user_id"] == user.pk
    assert not ResetPasswordForm(user, dict(password1="short", password2="short")).is_valid()
    form = ResetPasswordForm(user, dict(password1=initial, password2=initial))
    assert form.is_valid()
    form.save()
    user.refresh_from_db()
    assert user.must_change_password
    client.force_login(user)
    client.post("/logout/")
    assert "_auth_user_id" not in client.session


def test_deploy_and_no_fallback(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "deploy"
    for name in ("gunicorn", "courseware-worker", "courseware-online"):
        unit = (root / f"{name}.service").read_text(encoding="utf8")
        assert "UMask=0027" in unit and 'ExecStartPre=/usr/bin/test "${DJANGO_DEBUG}" = false' in unit
    script = (root / "setup_ubuntu.sh").read_text(encoding="utf8")
    permissions = next(line for line in script.splitlines() if "chmod 750" in line)
    assert "umask 0022" in script and "sudo -u www-data" in script
    assert script.index("umask 0022") < script.index("python3 -m venv")
    assert 'sudo -u www-data "${VENV_DIR}/bin/gunicorn" --version' in script
    assert all(name in permissions for name in ("data/traces", "logs", "data/uploads"))

    def missing():
        raise PermanentLLMError("missing key")

    monkeypatch.setattr("app.core.orchestrator.build_llm_client", missing)
    with pytest.raises(PermanentLLMError):
        DefaultSubmissionOrchestrator()._generate(None, None, "auto", 0)


@pytest.mark.parametrize("batch", [False, True])
def test_rejection_revokes_inflight(course, batch):
    document()
    wrong = add_wrong(course, 1)
    _, plan = review_service.build_student_review(**SCOPE)
    tasks = db.ReviewTask.objects.filter(plan_id=plan.plan_id)
    attempt = source_attempt(wrong)
    job = online.enqueue(attempt, "practice", tasks.first())
    running = online.claim()
    assert running.pk == job.pk
    if batch:
        deactivate_document_questions("cls_01", "doc_01", reviewer_id="t01")
    else:
        DjangoTeacherRepository().record_question_review(class_id="cls_01", q_id="q1",
                                                         decision="rejected", reviewer_id="t01")
        course.refresh_from_db()
        assert course.status == "active"
    job.refresh_from_db()
    wrong.refresh_from_db()
    assert job.status == "cancelled" and not wrong.generation_token and wrong.state == "PENDING"
    assert tasks.exists() and not tasks.exclude(status="invalid").exists()
    assert online.enqueue(attempt, "practice", tasks.first()) is None
    assert source_attempt(wrong) == attempt
    llm = MockLLM(responses={"A2": {"question": question_payload(
        stem="另一个情境如何分析？", quote="训练与验证")}})
    service = DefaultSubmissionOrchestrator(llm=llm)
    online.execute(running, service)
    assert not llm.calls
    fresh = online.enqueue(attempt)
    assert fresh.status == "queued" and online.run_once(service)
    fresh.refresh_from_db()
    assert fresh.status == "done" and fresh.assignment.question.status == "active"
    assert fresh.assignment.question_id != attempt.question_id
    assert db.Attempt.objects.filter(pk=attempt.pk, question__status="rejected").exists()


def test_exclusive_task(course, client):
    document()
    wrong = add_wrong(course, 2)
    _, plan = review_service.build_student_review(**SCOPE)
    first, second, *_ = db.ReviewTask.objects.filter(plan_id=plan.plan_id)
    client.force_login(db.User.objects.get(pk="s01"))
    assert client.post(BASE + f"review/tasks/{second.pk}/start/").status_code == 409
    source = source_attempt(wrong)
    assert online.enqueue(source, "practice", first)
    assert online.enqueue(source, "practice", second) is None
    assert not can_start(second.pk, wrong, second.document_id)
    llm = MockLLM()
    DefaultSubmissionOrchestrator(llm=llm).complete_followup(
        **SCOPE, attempt_id=source.pk, review_task_id=second.pk)
    assert not llm.calls and db.OnlineJob.objects.count() == 1
    first.status = "completed"
    first.save()
    assert can_start(second.pk, wrong, second.document_id)


def test_a2_local_budget(kp, blocks, locator):
    author = DefaultQuestionAuthor()
    decisions = []
    llm = MockLLM(budget=PromptBudget(4000, 256))
    huge = kp.model_copy(update={"title": "汉" * 6000})
    assert author.generate_questions_for_kp(huge, blocks, llm=llm, locator=locator, decisions=decisions) == []
    assert not llm.calls and decisions[0]["reason"] == "prompt_budget_exceeded"
    long_blocks = [b.model_copy(update={"raw_text": b.raw_text + "汉" * 12000}) for b in blocks]
    author.generate_questions_for_kp(kp, long_blocks, llm=llm, locator=locator)
    assert llm.calls and "汉" in llm.calls[0]["user_prompt"]


def test_a2_skips_one_kp_and_continues(kp, blocks, locator):
    llm = MockLLM(responses={"A2": {"questions": [question_payload(quote=kp.sources[0].quote)]}})
    author = DefaultQuestionAuthor()
    worker = CourseBuildWorker(store=None, author=author, llm=llm, locator=locator, max_workers=1)
    decisions = []
    huge = kp.model_copy(update={"kp_id": "oversize", "title": "汉" * 40000})
    questions = worker._generate_questions_concurrently([huge, kp], blocks, 1, decisions=decisions)
    assert decisions[0]["kp_id"] == "oversize" and decisions[0]["reason"] == "prompt_budget_exceeded"
    assert questions and questions[0].kp_id == kp.kp_id


@pytest.mark.django_db
def test_production_defaults_without_demo_fixture(settings):
    assert not settings.DEBUG
    with pytest.raises(CommandError):
        call_command("seed_demo")
    admin = db.User.objects.create(username="disabled_login", is_staff=True, is_superuser=True)
    with pytest.raises(CommandError):
        call_command("check_admin_access")
    admin.set_unusable_password()
    admin.save()
    with pytest.raises(CommandError):
        call_command("check_admin_access")
    admin.set_password("ValidLocal!922")
    admin.save()
    call_command("check_admin_access", stdout=StringIO())


def test_seed_preserves_name_and_rejects_conflicts(course):
    teacher = db.User.objects.get(pk="t01")
    teacher.display_name = "教师新姓名"
    teacher.save()
    call_command("seed_demo", stdout=StringIO())
    teacher.refresh_from_db()
    assert teacher.display_name == "教师新姓名"
    original = teacher.password
    db.User.objects.filter(pk="s03").update(role="teacher")
    with pytest.raises(CommandError):
        call_command("seed_demo", reset_passwords=True)
    teacher.refresh_from_db()
    assert teacher.password == original and db.User.objects.get(pk="s03").role == "teacher"
    db.User.objects.filter(pk="s03").update(username="different", role="student")
    with pytest.raises(CommandError):
        call_command("seed_demo")
    db.ClassMembership.objects.filter(student_id="s03").delete()
    db.User.objects.filter(pk="s03").delete()
    db.User.objects.create(username="s03", role="student")
    with pytest.raises(CommandError):
        call_command("seed_demo")


@pytest.mark.parametrize("normalized", [False, True])
def test_budget_never_sends_partial_anchor(kp, blocks, locator, normalized):
    author = DefaultQuestionAuthor()
    anchor = kp.sources[0]
    block = next(b for b in blocks if (b.page, b.block_id) == (anchor.page, anchor.block_id))
    quote = "引文" * 50
    raw = "引 文" * 50 if normalized else quote
    source = f"[第{block.page}页/{block.block_id}] {raw}"
    block = block.model_copy(update={"raw_text": "甲" * 500 + raw + "乙" * 500})
    anchor = anchor.model_copy(update={"quote": quote, "match": "normalized" if normalized else "exact"})
    kp = kp.model_copy(update={"sources": [anchor]})
    prompt = author._build_generation_prompt(kp, [block], 1, source=source)
    budget = PromptBudget(4000, 128)
    limit = budget.estimate(_A2_SYSTEM_PROMPT, prompt, metadata=request_metadata(MockLLM(), 0.8))
    decisions = []
    small = MockLLM(budget=PromptBudget(limit - 1, 128))
    author.generate_questions_for_kp(kp, [block], n=1, llm=small, locator=locator, decisions=decisions)
    assert not small.calls and decisions[0]["reason"] == "prompt_budget_exceeded"
    exact = MockLLM(budget=PromptBudget(limit, 128))
    author.generate_questions_for_kp(kp, [block], n=1, llm=exact, locator=locator)
    assert exact.calls and all(raw in call["user_prompt"] for call in exact.calls)


@pytest.mark.parametrize("decoy", ["page", "other_block"])
def test_budget_requires_anchor_in_its_own_raw_window(kp, blocks, locator, decoy):
    author = DefaultQuestionAuthor()
    base = blocks[0]
    first = base.model_copy(update={"page": 12, "block_id": "b", "raw_text": "12" + "甲" * 200})
    anchor = kp.sources[0].model_copy(update={
        "document_id": first.document_id, "page": 12, "block_id": "b",
        "start": 0, "end": 2, "quote": "12", "match": "exact"})
    inputs, anchors = [first], [anchor]
    visible = "1"
    if decoy == "other_block":
        first = first.model_copy(update={"page": 3})
        other = first.model_copy(update={"block_id": "second-block", "raw_text": "12"})
        inputs = [first, other]
        anchors = [anchor.model_copy(update={"page": 3, "end": 202, "quote": first.raw_text}),
                   anchor.model_copy(update={"page": 3, "block_id": other.block_id})]
        visible = "12"
    kp = kp.model_copy(update={"sources": anchors})
    source = f"[第{first.page}页/b] {visible}"
    prompt = author._build_generation_prompt(kp, inputs, 1, source=source)
    limit = PromptBudget(4000, 128).estimate(
        _A2_SYSTEM_PROMPT, prompt, metadata=request_metadata(MockLLM(), 0.8))
    llm = MockLLM(budget=PromptBudget(limit, 128))
    decisions = []
    assert author.generate_questions_for_kp(
        kp, inputs, n=1, llm=llm, locator=locator, decisions=decisions) == []
    assert not llm.calls and decisions[0]["reason"] == "prompt_budget_exceeded"
