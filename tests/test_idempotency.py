"""作答标识、权限与表单写操作的边界验收。"""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier

from tests.support import post_and_wait
import pytest
from django.core.management import call_command
from django.test import Client

from app.core.fsm import InvalidTransition
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models
from app.modules.grader import grader_service
from tests.test_student_flow import course


def test_reused_attempt_id_with_changed_answer_or_student_is_rejected(course):
    service = DefaultSubmissionOrchestrator()
    service.handle_submission(attempt_id="same", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    for student_id, option in (("s01", "B"), ("s02", "C")):
        with pytest.raises(InvalidTransition):
            service.handle_submission(attempt_id="same", student_id=student_id,
                class_id="cls_01", q_id="Q07", selected_option=option, latency_s=1)
    assert models.Attempt.objects.count() == 1
    assert models.WrongEvent.objects.count() == 1
    assert models.WrongItemSource.objects.count() == 1


def test_student_submit_and_followup_require_csrf(course):
    client = Client(enforce_csrf_checks=True)
    client.force_login(models.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/Q07/")
    assert page.status_code == 200
    token = client.cookies["csrftoken"].value
    url = "/student/classes/cls_01/questions/Q07/submit/"
    payload = {"attempt_id": "csrf-1", "selected_option": "C", "latency_s": "1"}
    assert client.post(url, payload).status_code == 403
    assert models.Attempt.objects.count() == 0
    accepted = client.post(url, payload, HTTP_X_CSRFTOKEN=token)
    assert accepted.status_code == 200
    followup = "/student/classes/cls_01/attempts/csrf-1/followup/"
    assert client.post(followup).status_code == 403
    assert models.Feedback.objects.count() == 0
    assert post_and_wait(client, followup, HTTP_X_CSRFTOKEN=token).status_code == 200
    assert models.Feedback.objects.count() == 1


def test_cross_class_submission_cannot_create_attempt(course):
    client = Client()
    client.force_login(models.User.objects.get(pk="s03"))
    response = client.post("/student/classes/cls_01/questions/Q07/submit/",
        {"attempt_id": "foreign", "selected_option": "C", "latency_s": "1"})
    assert response.status_code == 404
    assert not models.Attempt.objects.filter(pk="foreign").exists()


def test_simultaneous_same_attempt_is_saved_once(demo_mode, transactional_db, monkeypatch):
    call_command("seed_demo", stdout=StringIO())
    kp = models.KnowledgePoint.objects.create(kp_id="K07", course_id="c1",
        classroom_id="cls_01", title="过拟合", summary="训练与验证表现不一致",
        sources=[{"document_id": "doc_01", "page": 5, "block_id": "p5-b2",
                  "start": 0, "end": 5, "quote": "训练与验证", "match": "exact"}],
        difficulty=0.5)
    question = models.Question.objects.create(q_id="Q07", kp=kp, stem="哪种情况是过拟合？",
        answer="A", evidence=kp.sources[0], difficulty=0.5)
    for index, option in enumerate("ABCD"):
        models.QuestionOption.objects.create(question=question, option_id=option,
            text=f"选项{option}", order=index)
    barrier = Barrier(2)
    calls = []
    original = grader_service.grade_attempt

    def counted_grade(**kwargs):
        calls.append(kwargs["attempt_id"])
        return original(**kwargs)

    monkeypatch.setattr(grader_service, "grade_attempt", counted_grade)
    service = DefaultSubmissionOrchestrator()

    def submit():
        # IMMEDIATE locks before the first read, so synchronize arrival before entry.
        barrier.wait(timeout=10)
        return service.handle_submission(attempt_id="simultaneous",
            student_id="s01", class_id="cls_01", q_id="Q07",
            selected_option="C", latency_s=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]
    assert calls == ["simultaneous"]
    assert sorted(r.grade.is_duplicate for r in results) == [False, True]
    assert models.Attempt.objects.count() == 1
    assert models.WrongEvent.objects.count() == 1
    assert models.WrongItemSource.objects.count() == 1
