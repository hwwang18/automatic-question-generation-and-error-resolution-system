"""TC-P1-01: document gates are independent of editorial rejection."""
import pytest
from django.test import Client
from django.urls import reverse

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.core.schemas import ExtractionMetrics
from app.db import models as db
from app.ui.teacher import DjangoTeacherRepository
from app.worker.runner import DjangoBuildJobStore, StaleBuildRun
from tests.test_student_flow import course

ROOT = "/student/classes/cls_01/"
URL = "/teacher/classes/cls_01/documents/doc_01/publication/"
ARGS = dict(student_id="s01", class_id="cls_01", attempt_id="a1")


@pytest.fixture
def lesson(course):
    doc = db.Document.objects.create(document_id="doc_01", classroom_id="cls_01",
        course_id="c1", file_type="pdf", original_name="lesson.pdf",
        stored_path="private/lesson.pdf", uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证表现不一致", norm_text="训练与验证表现不一致")
    return doc


@pytest.fixture
def teacher(lesson):
    client = Client()
    client.force_login(db.User.objects.get(pk="t01"))
    return client


@pytest.fixture
def student(lesson):
    client = Client()
    client.force_login(db.User.objects.get(pk="s01"))
    return client


def switch(client, enabled=False):
    response = client.post(URL, {"enabled": int(enabled)})
    assert response.status_code == 302


class Author:
    count = 0
    pause = None

    def generate_variant(self, kp, blocks, original_question, target_axis, seen_stems, **kwargs):
        self.count += 1
        if self.pause:
            self.pause()
        return original_question.model_copy(update=dict(q_id=f"V{self.count}",
            variant_of=original_question.q_id, variant_axis=target_axis,
            stem=f"新的案例 {self.count}"))


@pytest.fixture
def service(lesson):
    svc = DefaultSubmissionOrchestrator(llm=MockLLM(), author=Author())
    svc.handle_submission(**ARGS, q_id="Q07", selected_option="C", latency_s=1)
    return svc


def test_disabled_continuation(teacher, student, service):
    switch(teacher)
    wrong = db.WrongItem.objects.get()
    url = reverse("student_continue_wrong", args=["cls_01", wrong.pk])
    assert "已停用" in student.get(url).content.decode()
    assert "已停用" in student.get(reverse("student_wrong_book", args=["cls_01"])).content.decode()
    assert not service.complete_followup(**ARGS).next_variant
    assert service.author.count == 0 and not db.Feedback.objects.exists()
    assert db.Question.objects.count() == 1 and not db.VariantAssignment.objects.exists()


@pytest.mark.parametrize("resume", [False, True])
def test_late_variant(teacher, service, resume):
    def pause():
        switch(teacher)
        if resume:
            switch(teacher, True)
    service.author.pause = pause
    assert not service.complete_followup(**ARGS).next_variant
    assert service.author.count == 1 and db.Question.objects.count() == 1
    assert not db.VariantAssignment.objects.exists()
    assert db.WrongItem.objects.get().state == "PENDING"


def test_revoke(teacher, student, service):
    result = service.complete_followup(**ARGS)
    assert result.next_variant
    switch(teacher)
    assert db.VariantAssignment.objects.get().revoked
    assert not student.get(ROOT+"rail/").context["rail"]["items"]
    assert student.get(ROOT+"questions/V1/").status_code == 404
    assert student.post(ROOT+"questions/V1/submit/", dict(attempt_id="old",
        selected_option="A", variant_assignment_id=result.next_variant.variant_assignment_id)).status_code == 409
    assert db.Attempt.objects.count() == 1


def test_old_page(teacher, student):
    url = ROOT+"questions/Q07/"
    assert student.get(url).status_code == 200
    switch(teacher)
    assert student.get(url).status_code == 404
    assert student.get(ROOT+"practice/").status_code == 200
    payload = dict(attempt_id="old", selected_option="C", publication_version=0)
    for enabled in (False, True):
        switch(teacher, enabled)
        result = student.post(url+"submit/", payload)
        assert result.status_code == 409 and "停用" in result.content.decode()
        assert not db.Attempt.objects.exists() and not db.WrongEvent.objects.exists()
    page = student.get(url)
    assert page.context["publication_version"] == 2
    payload["publication_version"] = 2
    assert student.post(url+"submit/", payload).status_code == 200


def test_keep_history(teacher, student, service):
    service.complete_followup(**ARGS)
    before = db.Feedback.objects.values().get()
    switch(teacher)
    html = student.get(ROOT+"history/").content.decode()
    assert "哪种情况是过拟合" in html and "选项C" in html and "选项A" in html
    assert db.Feedback.objects.values().get() == before
    assert not db.Attempt.objects.get().is_correct


def reject(qid):
    DjangoTeacherRepository().record_question_review(class_id="cls_01",
        q_id=qid, decision="rejected", reviewer_id="t01")


def test_single_rejection(teacher, service):
    service.complete_followup(**ARGS)
    reject("V1")
    assert service.complete_followup(**ARGS).next_variant.q_id == "V2"
    assert db.VariantAssignment.objects.get(question_id="V1").revoked


def test_resume_keeps_rejection(teacher, service):
    service.complete_followup(**ARGS)
    reject("Q07")
    switch(teacher)
    switch(teacher, True)
    assert db.Question.objects.get(pk="Q07").status == "rejected"
    assert db.VariantAssignment.objects.get().revoked


def test_build_token_and_scope(lesson, teacher, student):
    db.BuildJob.objects.create(job_id="job", document=lesson, course_id="c1", classroom_id="cls_01")
    store = DjangoBuildJobStore()
    task = store.claim_next_queued_job()
    assert student.post(URL, {"enabled": 0}).status_code == 403
    assert teacher.post(URL.replace("cls_01", "cls_02"), {"enabled": 0}).status_code == 404
    switch(teacher)
    assert db.BuildJob.objects.get().status == "interrupted"
    status = teacher.get("/teacher/classes/cls_01/jobs/job/")
    assert status.status_code == 200 and "课件已停用" in status.content.decode()
    assert "重试建库" not in status.content.decode()
    with pytest.raises(ValueError):
        DjangoTeacherRepository().retry_job("cls_01", "job")
    switch(teacher, True)
    with pytest.raises(StaleBuildRun):
        store.commit_build_results(job_id="job", document_id=lesson.pk, kps=[],
            questions=[], metrics=ExtractionMetrics(document_id=lesson.pk), run_token=task.run_token)
    assert db.BuildJob.objects.get().status == "interrupted"


def test_stop_during_repair_blocks_further_model_calls(teacher, service):
    class StopOnFirstCandidate(MockLLM):
        def generate_json(self, **kwargs):
            result = super().generate_json(**kwargs)
            if kwargs["module"] == "A2":
                switch(teacher)
            return result

    service.llm = StopOnFirstCandidate(responses={"A2": {}})
    service.author = None
    assert service.complete_followup(**ARGS).next_variant is None
    assert [call["module"] for call in service.llm.calls].count("A2") == 1
    assert db.WrongItem.objects.get().state == "PENDING"


def test_stopped_followup_explains_reason(teacher, student, service):
    switch(teacher)
    for method in (student.get, student.post):
        result = method(ROOT+"attempts/a1/followup/")
        assert "已停用" in result.content.decode()
    assert not db.Feedback.objects.exists()


def test_build_model_guard_survives_restart(lesson, teacher):
    from app.worker.runner import _build_client
    db.BuildJob.objects.create(job_id="j", document=lesson, course_id="c1", classroom_id="cls_01")
    store = DjangoBuildJobStore()
    task = store.claim_next_queued_job()
    client = MockLLM()
    guarded = _build_client(client, task)
    switch(teacher)
    switch(teacher, True)
    DjangoTeacherRepository().retry_job("cls_01", "j")
    assert store.claim_next_queued_job().run_token != task.run_token
    with pytest.raises(StaleBuildRun):
        guarded.generate_json(module="A2")
    assert not client.calls


def test_bulk_withdrawal_does_not_disable_document(teacher, lesson, service):
    html = teacher.get("/teacher/classes/cls_01/courseware/").content.decode()
    assert "停用题目" in html and "停用课件" in html
    assert teacher.post(URL.replace("publication/", "deactivate/")).status_code == 302
    lesson.refresh_from_db()
    assert lesson.publication_enabled and lesson.publication_version == 0
    assert db.Question.objects.get().status == "rejected"
    # 使用真实出题器校验新候选，避免替身把原题的退回状态复制给新题。
    from tests.support import question_payload
    service.author = None
    service.llm.responses["A2"] = {"question": question_payload(stem="另一个情境如何分析？", quote="训练与验证")}
    assert service.complete_followup(**ARGS).next_variant


def test_no_network_retry_after_stop(teacher, service):
    import httpx
    from app.core.llm import DeepSeekClient

    requests = []

    def respond(request):
        requests.append(request.url.path)
        switch(teacher)
        return httpx.Response(500, text="temporary")

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="https://mock.invalid") as http:
        service.llm = DeepSeekClient(api_key="fake", http_client=http, sleep=lambda _: None)
        assert service.complete_followup(**ARGS).next_variant is None
    assert len(requests) == 1
    assert not db.Feedback.objects.exists() and not db.VariantAssignment.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_two_connections_pause_variant_and_build(teacher, lesson, service):
    """在线请求停在模型外部等待点，教师从另一连接停用并恢复。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import connections

    db.BuildJob.objects.create(job_id="j", document=lesson, course_id="c1", classroom_id="cls_01")
    store = DjangoBuildJobStore()
    task = store.claim_next_queued_job()
    started, resume = Event(), Event()

    def pause():
        started.set()
        assert resume.wait(10)

    def run():
        try:
            return service.complete_followup(**ARGS)
        finally:
            connections.close_all()

    service.author.pause = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(run)
        try:
            assert started.wait(10)
            switch(teacher)
            switch(teacher, True)
        finally:
            resume.set()
        assert result.result(timeout=10).next_variant is None
    with pytest.raises(StaleBuildRun):
        store.commit_build_results(job_id="j", document_id=lesson.pk,
            kps=[db.KnowledgePoint.objects.get().to_schema()],
            questions=[db.Question.objects.get().to_schema()],
            metrics=ExtractionMetrics(document_id=lesson.pk), run_token=task.run_token)
    assert db.BuildJob.objects.get().status == "interrupted"
    assert db.Question.objects.count() == db.KnowledgePoint.objects.count() == 1
    assert not db.VariantAssignment.objects.exists()
