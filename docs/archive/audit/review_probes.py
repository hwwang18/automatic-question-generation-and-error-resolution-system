"""审查反例。通过代表复现旧行为，修复后应反转断言。仅在 pytest 测试库运行。"""
import pytest
from tests.conftest import kp, blocks, locator, mock_data
from tests.test_student_flow import course
from tests.test_author import _author
from tests.support import ScriptedLLM, generation_response, question_payload
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.core.schemas import ParsedBlock
from app.db import models as db
from app.core.llm import MockLLM


@pytest.fixture(autouse=True)
def faster_seed(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def test_ambiguous_answer(kp, blocks, locator):
    data = generation_response(question_payload(answer="A/B"))
    rows = _author().generate_questions_for_kp(
        kp, blocks, n=1, llm=ScriptedLLM([data]), locator=locator)
    assert (rows[0].status, rows[0].answer) == ("active", "A")


def test_disclosed_letter(kp, blocks, locator):
    data = generation_response(question_payload(stem="本题正确答案是A，请选择。"))
    rows = _author().generate_questions_for_kp(
        kp, blocks, n=1, llm=ScriptedLLM([data]), locator=locator)
    assert rows[0].status == "active"


def test_span(locator):
    chunks = [ParsedBlock(document_id="d", page=i, block_id=str(i),
                          raw_text=t, norm_text=t) for i, t in enumerate(
                              ["模型在训练集", "表现良好"], 1)]
    a = locator.locate_quote("训练集表现良好", chunks)
    assert a.is_student_ready and a.page == 1
    assert chunks[0].norm_text[a.start:a.end] == "训练集" != a.quote


def test_review_promotes_duplicate(course, client):
    course.status = "needs_review"
    course.save()
    course.options.update(text="相同选项")
    client.force_login(db.User.objects.get(pk="t01"))
    r = client.post("/teacher/classes/cls_01/questions/Q07/review/", {"decision": "approved"})
    assert r.status_code == 302
    course.refresh_from_db()
    assert course.status == "active"
    client.force_login(db.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/Q07/")
    assert page.status_code == 200 and page.content.decode().count("相同选项") == 4


def test_rejected_variant_blocks_replacement(course, client):
    doc = db.Document.objects.create(document_id="doc_01", classroom_id="cls_01",
        course_id="c1", file_type="pdf", version=1, original_name="lesson.pdf",
        stored_path="private/lesson.pdf", file_size=20, uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证", norm_text="训练与验证")
    class Author:
        calls = 0

        def generate_variant(self, kp, blocks, original, axis, seen, **kwargs):
            self.calls += 1
            return original.model_copy(update=dict(q_id=f"v{self.calls}",
                variant_of=original.q_id, variant_axis=axis, stem=f"新题{self.calls}"))

    author = Author()
    svc = DefaultSubmissionOrchestrator(llm=MockLLM(), author=author)
    args = dict(attempt_id="aa", student_id="s01", class_id="cls_01")
    svc.handle_submission(**args, q_id="Q07", selected_option="B", latency_s=1)
    assert svc.complete_followup(**args).next_variant.q_id == "v1"
    client.force_login(db.User.objects.get(pk="t01"))
    assert client.post("/teacher/classes/cls_01/questions/v1/review/",
                       {"decision": "rejected"}).status_code == 302
    assert svc.complete_followup(**args).next_variant.q_id == "v1"
    assert author.calls == 2 and not db.Question.objects.filter(pk="v2").exists()
    client.force_login(db.User.objects.get(pk="s01"))
    assert client.get("/student/classes/cls_01/questions/v1/").status_code == 404

@pytest.mark.parametrize("correct_retest", [True, False])
def test_retest_and_followup(course, correct_retest):
    doc = db.Document.objects.create(document_id="doc_01", classroom_id="cls_01",
        course_id="c1", file_type="pdf", version=1, original_name="lesson.pdf",
        stored_path="private/lesson.pdf", file_size=20, uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证", norm_text="训练与验证")
    llm = MockLLM()
    svc = DefaultSubmissionOrchestrator(llm=llm)
    scope = dict(student_id="s01", class_id="cls_01")
    svc.handle_submission(**scope, attempt_id="start", q_id="Q07", selected_option="C", latency_s=1)
    def follow(a):
        return svc.complete_followup(**scope, attempt_id=a)
    assert follow("start").wrong_item.state == "BLOCKED"
    prior = "start"
    for i, kind in enumerate(["recovery", "practice", "practice", "review"], 1):
        llm.responses["A2"] = {"question": question_payload(stem=f"情境{i}应如何分析？", quote="训练与验证")}
        v = follow(prior).next_variant
        assignment = db.VariantAssignment.objects.get(question_id=v.q_id)
        assert assignment.kind == kind
        prior = f"submit{i}"
        result = svc.handle_submission(**scope, attempt_id=prior, q_id=v.q_id,
            selected_option="A" if i == 4 and correct_retest else "B",
            variant_assignment_id=assignment.pk, latency_s=1)
        assert result.wrong_item.variant_count == min(i, 3)
        if i == 3:
            assert result.wrong_item.state == "STUBBORN"
    assert result.wrong_item.state == ("RESOLVED" if correct_retest else "STUBBORN")
    from app.modules.resolver import review_service
    report, plan = review_service.build_student_review(**scope, llm=llm)
    assert plan.rounds[2 if correct_retest else 0].count > 0
    assert follow("submit3" if correct_retest else prior).next_variant is None
    assert not db.VariantAssignment.objects.filter(consumed=False).exists()
    if correct_retest:
        reopened = svc.handle_submission(**scope, attempt_id="again", q_id="Q07",
            selected_option="B", latency_s=1).wrong_item
        assert (reopened.state, reopened.cycle_no, reopened.variant_count) == ("PENDING", 2, 0)
