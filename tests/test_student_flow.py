"""学生端隔离、答前隐藏答案与重复提交的数据库行为。"""

from io import StringIO

from tests.support import post_and_wait
import pytest
from django.core.management import call_command
from django.test import Client

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as models
from app.modules.resolver import DefaultReviewAndReportService


@pytest.fixture
def course(demo_mode, db):
    call_command("seed_demo", stdout=StringIO())
    kp = models.KnowledgePoint.objects.create(kp_id="K07", course_id="c1",
        classroom_id="cls_01", title="过拟合", summary="训练与验证表现不一致",
        sources=[{"document_id":"doc_01", "page":5, "block_id":"p5-b2",
                  "start":0, "end":5, "quote":"训练与验证", "match":"exact"}],
        difficulty=0.5)
    q = models.Question.objects.create(q_id="Q07", kp=kp, stem="哪种情况是过拟合？",
        answer="A", evidence=kp.sources[0], difficulty=0.5)
    for index, option in enumerate("ABCD"):
        models.QuestionOption.objects.create(question=q, option_id=option,
            text=f"选项{option}", why_wrong="忽视验证表现" if option != "A" else "",
            order=index)
    return q


def test_idempotent_submission_and_student_isolation(course):
    service = DefaultSubmissionOrchestrator()
    first = service.handle_submission(attempt_id="a1", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    repeat = service.handle_submission(attempt_id="a1", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    assert first.wrong_item.state == "PENDING"
    assert repeat.grade.is_duplicate
    assert models.Attempt.objects.count() == models.WrongEvent.objects.count() == 1
    assert models.WrongItemSource.objects.count() == 1
    assert models.WrongItem.objects.get().student_id == "s01"


def test_student_page_hides_answer_and_cross_student_followup_404(course):
    client = Client()
    client.force_login(models.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/Q07/")
    assert page.status_code == 200
    assert b'name="selected_option"' in page.content
    assert b'"answer"' not in page.content
    assert b'why_wrong' not in page.content
    result = client.post("/student/classes/cls_01/questions/Q07/submit/",
        {"attempt_id":"a2", "selected_option":"C", "latency_s":"1"})
    assert result.status_code == 200
    completed = client.get("/student/classes/cls_01/practice/")
    assert completed.status_code == 200 and "已练完" in completed.content.decode("utf-8")
    start = client.get("/student/classes/cls_01/attempts/a2/followup/")
    assert start.status_code == 200
    assert models.Feedback.objects.count() == 0  # GET 不生成讲解或写库
    generated = post_and_wait(client, "/student/classes/cls_01/attempts/a2/followup/")
    assert generated.status_code == 200
    assert models.Feedback.objects.count() == 1
    client.force_login(models.User.objects.get(pk="s02"))
    assert client.get("/student/classes/cls_01/attempts/a2/followup/").status_code == 404


def test_teacher_cannot_access_student_dashboard(course):
    client = Client()
    client.force_login(models.User.objects.get(pk="t01"))
    assert client.get("/student/").status_code == 403


def test_wrong_answer_feedback_variant_and_resolution(course):
    teacher = models.User.objects.get(pk="t01")
    document = models.Document.objects.create(document_id="doc_01",
        classroom_id="cls_01", course_id="c1", file_type="pdf", version=1,
        original_name="lesson.pdf", stored_path="private/lesson.pdf",
        file_size=20, uploaded_by=teacher)
    models.DocumentBlock.objects.create(document=document, page=5,
        block_id="p5-b2", raw_text="训练与验证表现不一致是过拟合。",
        norm_text="训练与验证表现不一致是过拟合。")
    class Author:
        def generate_variant(self, kp, blocks, original_question, target_axis,
                             seen_stems, *, llm, locator):
            assert kp.kp_id == "K07" and blocks
            return original_question.model_copy(update={
                "q_id": "Q07-V1", "variant_of": original_question.q_id,
                "variant_axis": target_axis, "stem": "换一种说法：哪种情况是过拟合？",
            })
    llm = MockLLM(responses={"A3": {
        "misconception":"只看训练表现", "why_wrong":"忽视验证表现",
        "evidence":"训练与验证", "contrast":"同时看训练和验证",
        "hint":"对照两个数据集",
    }})
    service = DefaultSubmissionOrchestrator(llm=llm, author=Author())
    service.handle_submission(attempt_id="a1", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    followup = service.complete_followup(attempt_id="a1", student_id="s01",
                                         class_id="cls_01")
    assert followup.feedback.evidence.quote == "训练与验证"
    assert followup.next_variant.q_id == "Q07-V1"
    assert "answer" not in followup.next_variant.model_dump()
    repeated = service.complete_followup(attempt_id="a1", student_id="s01",
                                         class_id="cls_01")
    assert repeated.next_variant.variant_assignment_id == followup.next_variant.variant_assignment_id
    assert models.VariantAssignment.objects.count() == 1
    resolved = service.handle_submission(attempt_id="a2", student_id="s01",
        class_id="cls_01", q_id="Q07-V1", selected_option="A", latency_s=1,
        variant_assignment_id=followup.next_variant.variant_assignment_id)
    assert resolved.wrong_item.state == "RESOLVED"
    assert resolved.wrong_item.resolved_by_attempt_id == "a2"
    assert models.VariantAssignment.objects.get().consumed
    report, _ = DefaultReviewAndReportService().build_student_review(
        student_id="s01", class_id="cls_01", llm=MockLLM())
    assert "第 5 页" in report.narrative_md
    assert "训练与验证" in report.narrative_md


def test_review_and_class_report_are_derived_from_persisted_attempts(course):
    DefaultSubmissionOrchestrator().handle_submission(attempt_id="a1",
        student_id="s01", class_id="cls_01", q_id="Q07",
        selected_option="C", latency_s=1)
    service = DefaultReviewAndReportService()
    report, plan = service.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    assert report.summary["wrong"] == 1
    assert report.weak_kps[0]["kp_id"] == "K07"
    assert len(plan.rounds) == 3 and sum(r.count for r in plan.rounds) <= 20
    class_report = service.build_class_report(class_id="cls_01")
    assert class_report.students == 2
    assert class_report.kp_weakness[0]["unresolved_rate"] == 0.5
    assert class_report.kp_weakness[0]["top_wrong_option"] == "C"
    assert "student_id" not in class_report.model_dump_json()


def test_consecutive_reviews_count_only_new_attempts(course):
    orchestrator = DefaultSubmissionOrchestrator()
    reviews = DefaultReviewAndReportService()
    orchestrator.handle_submission(attempt_id="a1", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    first, _ = reviews.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    orchestrator.handle_submission(attempt_id="a2", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="A", latency_s=1)
    second, _ = reviews.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    third, _ = reviews.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    assert (first.summary["attempts"], first.summary["wrong"]) == (1, 1)
    assert (second.summary["attempts"], second.summary["wrong"]) == (1, 0)
    assert third.report_id == second.report_id
    assert second.weak_kps[0]["total"] == 1  # 历史薄弱度仍保留


def test_new_attempt_tied_to_last_review_timestamp_is_still_counted(course):
    """回归：新作答的 created_at 与上次复盘 generated_at 撞到同一微秒时也不漏算。"""
    orchestrator = DefaultSubmissionOrchestrator()
    reviews = DefaultReviewAndReportService()
    orchestrator.handle_submission(attempt_id="a1", student_id="s01",
        class_id="cls_01", q_id="Q07", selected_option="C", latency_s=1)
    first, _ = reviews.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    # 直接造一条 created_at 恰好等于上次复盘 generated_at 的作答（时间戳撞车）
    models.Attempt.objects.create(attempt_id="a2", student_id="s01",
        classroom_id="cls_01", question_id="Q07", answer="A",
        is_correct=True, latency_s=1, created_at=first.generated_at)
    second, _ = reviews.build_student_review(student_id="s01",
        class_id="cls_01", llm=MockLLM())
    assert (second.summary["attempts"], second.summary["wrong"]) == (1, 0)


def test_http_wrong_feedback_variant_and_resolution(course, monkeypatch):
    teacher = models.User.objects.get(pk="t01")
    document = models.Document.objects.create(document_id="doc_01",
        classroom_id="cls_01", course_id="c1", file_type="pdf", version=1,
        original_name="lesson.pdf", stored_path="private/lesson.pdf",
        file_size=20, uploaded_by=teacher)
    models.DocumentBlock.objects.create(document=document, page=5,
        block_id="p5-b2", raw_text="训练与验证表现不一致是过拟合。",
        norm_text="训练与验证表现不一致是过拟合。")

    class Author:
        def generate_variant(self, kp, blocks, original_question, target_axis,
                             seen_stems, *, llm, locator):
            return original_question.model_copy(update={
                "q_id": "Q07-V1", "variant_of": original_question.q_id,
                "variant_axis": target_axis, "stem": "变式：哪种情况是过拟合？",
            })

    llm = MockLLM(responses={"A3": {
        "misconception": "只看训练表现", "why_wrong": "忽视验证表现",
        "evidence": "训练与验证", "contrast": "同时看训练和验证",
        "hint": "对照两个数据集",
    }})
    import app.ui.student as student_views
    monkeypatch.setattr(student_views, "submission_orchestrator",
        DefaultSubmissionOrchestrator(llm=llm, author=Author()))
    client = Client()
    client.force_login(models.User.objects.get(pk="s01"))
    assert client.get("/student/classes/cls_01/questions/Q07/").status_code == 200
    grade = client.post("/student/classes/cls_01/questions/Q07/submit/",
        {"attempt_id": "http-a1", "selected_option": "C", "latency_s": "1"},
        HTTP_HX_REQUEST="true")
    assert grade.status_code == 200 and b"hx-post" in grade.content
    feedback = post_and_wait(client, "/student/classes/cls_01/attempts/http-a1/followup/",
                           HTTP_HX_REQUEST="true")
    assert feedback.status_code == 200
    assert "训练与验证" in feedback.content.decode("utf-8")
    variant_page = client.get("/student/classes/cls_01/questions/Q07-V1/")
    assert variant_page.status_code == 200
    assert b'why_wrong' not in variant_page.content
    assignment_id = models.VariantAssignment.objects.get().pk
    resolved = client.post("/student/classes/cls_01/questions/Q07-V1/submit/",
        {"attempt_id": "http-a2", "selected_option": "A", "latency_s": "1",
         "variant_assignment_id": assignment_id})
    assert resolved.status_code == 200
    assert models.WrongItem.objects.get().state == "RESOLVED"
