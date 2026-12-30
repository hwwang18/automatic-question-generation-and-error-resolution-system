"""CR-20261229-01 / P1-02：按真实提交、反馈、继续入口逐步验证分配。"""

from tests.support import post_and_wait
import pytest

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db
from app.ui import student
from tests.support import question_payload
from tests.test_student_flow import course

BASE = "/student/classes/cls_01/"
SCOPE = dict(student_id="s01", class_id="cls_01")


@pytest.fixture(autouse=True)
def fast_passwords(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@pytest.fixture
def flow(course, client, monkeypatch):
    doc = db.Document.objects.create(document_id="doc_01", classroom_id="cls_01",
        course_id="c1", file_type="pdf", version=1, original_name="lesson.pdf",
        stored_path="private/lesson.pdf", file_size=20, uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证", norm_text="训练与验证")
    service = DefaultSubmissionOrchestrator(llm=MockLLM())
    monkeypatch.setattr(student, "submission_orchestrator", service)
    client.force_login(db.User.objects.get(pk="s01"))
    service.handle_submission(**SCOPE, attempt_id="a0", q_id="Q07", selected_option="B", latency_s=1)
    return service


def candidate(service, index):
    service.llm.responses["A2"] = {
        "question": question_payload(stem=f"情境{index}应如何分析？", quote="训练与验证")
    }


def generation_count(service):
    return sum(call["module"] == "A2" for call in service.llm.calls)


def pending():
    return db.VariantAssignment.objects.filter(consumed=False, revoked=False)


def submit(service, index, answer="B"):
    assignment = pending().get()
    result = service.handle_submission(**SCOPE, attempt_id=f"a{index}", q_id=assignment.question_id,
        selected_option=answer, variant_assignment_id=assignment.pk, latency_s=1)
    assignment.refresh_from_db()
    assert assignment.consumed and not assignment.revoked
    assert not pending().exists()
    return result


def misses(service, count):
    for i in range(1, count + 1):
        candidate(service, i)
        service.complete_followup(**SCOPE, attempt_id=f"a{i-1}")
        assert pending().get().kind == "practice"
        submit(service, i)


def manual(client, action):
    item = db.WrongItem.objects.get()
    start = client.get(BASE + f"wrong-items/{item.pk}/continue/", follow=True)
    assert start.status_code == 200
    assert f'name="intent" value="{action}"' in start.content.decode()
    response = post_and_wait(client, start.request["PATH_INFO"], {"intent": action})
    assert response.status_code == 200
    return pending().get()


@pytest.mark.parametrize("count,state", [(1, "PENDING"), (2, "PENDING"), (3, "STUBBORN")])
def test_01_to_03_practice_budget(flow, count, state):
    misses(flow, count)
    item = db.WrongItem.objects.get()
    assert (item.state, item.variant_count, item.cycle_no) == (state, count, 1)
    assert item.events.filter(type="STUBBORN").count() == int(count == 3)


def test_04_third_miss_explains_without_fourth_question(flow, client):
    misses(flow, 3)
    candidate(flow, 4)
    before = generation_count(flow)
    for _ in range(2):
        page = post_and_wait(client, BASE + "attempts/a3/followup/", HTTP_HX_REQUEST="true")
        assert page.status_code == 200
        assert generation_count(flow) == before and not pending().exists()
        assert "错题讲解" in page.content.decode() and "顽固" in page.content.decode()
    assert not db.Attempt.objects.get(pk="a3").is_correct
    assert db.Feedback.objects.filter(attempt_id="a3").count() == 1


def test_05_stubborn_only_explicit_retest(flow, client):
    misses(flow, 3)
    candidate(flow, 4)
    before = generation_count(flow)
    for data in ({"intent": "plan"}, {"intent": "recover"}, {"revisit": "1"}):
        post_and_wait(client, BASE + "attempts/a3/followup/", data)
        assert generation_count(flow) == before and not pending().exists()
    review = manual(client, "retest")
    assert (review.kind, review.cycle_no) == ("review", 1)
    assert generation_count(flow) == before + 1
    repeated = flow.complete_followup(**SCOPE, attempt_id="a3", intent="retest")
    assert repeated.next_variant.variant_assignment_id == review.pk
    assert generation_count(flow) == before + 1


def test_06_failed_retest_does_not_chain(flow, client):
    misses(flow, 3)
    candidate(flow, 4)
    manual(client, "retest")
    submit(flow, 4)
    candidate(flow, 5)
    before = generation_count(flow)
    result = flow.complete_followup(**SCOPE, attempt_id="a4")
    assert result.feedback and result.next_variant is None
    assert (result.wrong_item.state, result.wrong_item.variant_count) == ("STUBBORN", 3)
    assert generation_count(flow) == before and not pending().exists()


def test_07_correct_retest_resolves(flow, client):
    misses(flow, 3)
    candidate(flow, 4)
    manual(client, "retest")
    result = submit(flow, 4, "A")
    assert result.wrong_item.state == "RESOLVED"
    assert db.WrongEvent.objects.get(attempt_id="a4").type == "RESOLVED"
    candidate(flow, 5)
    before = generation_count(flow)
    for intent in ("auto", "plan", "retest"):
        assert flow.complete_followup(**SCOPE, attempt_id="a3", intent=intent).next_variant is None
    assert generation_count(flow) == before and not pending().exists()


def test_08_blocked_requires_recovery_and_shares_budget(flow, client):
    misses(flow, 2)
    flow.llm.responses["A2"] = {}
    assert flow.complete_followup(**SCOPE, attempt_id="a2").wrong_item.state == "BLOCKED"
    candidate(flow, 3)
    before = generation_count(flow)
    assert flow.complete_followup(**SCOPE, attempt_id="a2").next_variant is None
    assert generation_count(flow) == before
    assert manual(client, "recover").kind == "recovery"
    result = submit(flow, 3)
    item = result.wrong_item
    assert (item.state, item.variant_count, item.cycle_no) == ("STUBBORN", 3, 1)
