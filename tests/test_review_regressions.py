"""09ed58a 审查反例的修复后验收断言，原始脚本保留在仓库根目录。"""
import pytest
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
        kp, blocks, n=1, llm=ScriptedLLM([data] * 3), locator=locator)
    assert not rows


def test_disclosed_letter(kp, blocks, locator):
    data = generation_response(question_payload(stem="本题正确答案是A，请选择。"))
    rows = _author().generate_questions_for_kp(
        kp, blocks, n=1, llm=ScriptedLLM([data] * 3), locator=locator)
    assert not any(q.status == "active" for q in rows)


def test_span(locator):
    chunks = [ParsedBlock(document_id="d", page=i, block_id=str(i),
                          raw_text=t, norm_text=t) for i, t in enumerate(
                              ["模型在训练集", "表现良好"], 1)]
    a = locator.locate_quote("训练集表现良好", chunks)
    assert a is None or not a.is_student_ready


def test_review_cannot_promote_duplicate(course, client):
    course.status = "needs_review"
    course.save()
    course.options.update(text="相同选项")
    client.force_login(db.User.objects.get(pk="t01"))
    r = client.post("/teacher/classes/cls_01/questions/Q07/review/", {"decision": "approved"})
    assert r.status_code == 409
    course.refresh_from_db()
    assert course.status == "needs_review"
    client.force_login(db.User.objects.get(pk="s01"))
    page = client.get("/student/classes/cls_01/questions/Q07/")
    assert page.status_code == 404


def test_rejected_variant_replaced(course, client):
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
    assert svc.complete_followup(**args).next_variant.q_id == "v2"
    assert author.calls == 2 and db.Question.objects.filter(pk="v2").exists()
    assert db.VariantAssignment.objects.get(question_id="v1").revoked
    assert db.QuestionReview.objects.get().decision == "rejected"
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
        if kind in ("recovery", "review"):
            assert follow(prior).next_variant is None
            intent = "recover" if kind == "recovery" else "retest"
            v = svc.complete_followup(**scope, attempt_id=prior, intent=intent).next_variant
        else:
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
    llm.responses["A2"] = {"question": question_payload(stem="第五次新情境？", quote="训练与验证")}
    v = svc.complete_followup(**scope, attempt_id="submit3" if correct_retest else prior,
                              intent="revisit" if correct_retest else "retest").next_variant
    assert v and db.VariantAssignment.objects.get(pk=v.variant_assignment_id).kind == "review"
    again = svc.handle_submission(**scope, attempt_id="check5", q_id=v.q_id,
        selected_option="A", variant_assignment_id=v.variant_assignment_id, latency_s=1)
    assert again.wrong_item.state == "RESOLVED"
    assert db.WrongEvent.objects.last().type == ("REVISIT_OK" if correct_retest else "RESOLVED")
    assert not db.VariantAssignment.objects.filter(consumed=False).exists()
    if correct_retest:
        reopened = svc.handle_submission(**scope, attempt_id="again", q_id="Q07",
            selected_option="B", latency_s=1).wrong_item
        assert (reopened.state, reopened.cycle_no, reopened.variant_count) == ("PENDING", 2, 0)

def test_session_cap_and_report_link(course, client):
    from app.modules.resolver import review_service
    svc = DefaultSubmissionOrchestrator()
    scope = dict(student_id="s01", class_id="cls_01")
    for i in range(20):
        svc.handle_submission(**scope, attempt_id=str(i), q_id="Q07",
                              selected_option="A", latency_s=1)
    assert svc.handle_submission(**scope, attempt_id="19", q_id="Q07",
        selected_option="A", latency_s=1).grade.is_duplicate
    with pytest.raises(ValueError, match="上限"):
        svc.handle_submission(**scope, attempt_id="20", q_id="Q07",
                              selected_option="A", latency_s=1)
    client.force_login(db.User.objects.get(pk="s01"))
    assert client.get("/student/classes/cls_01/practice/").url.endswith("/review/")
    report, plan = review_service.build_student_review(**scope, llm=MockLLM())
    assert "本轮无错题" in report.narrative_md
    assert db.ReviewReport.objects.get(pk=report.report_id).plan.pk == plan.plan_id
    svc.handle_submission(**scope, attempt_id="20", q_id="Q07", selected_option="B", latency_s=1)
    assert db.Attempt.objects.filter(reviewed_in=None).count() == 1


def test_simulated_review_interleaving(course, monkeypatch):
    from app.modules.resolver import review_service, ReviewConflict
    scope = dict(student_id="s01", class_id="cls_01")
    DefaultSubmissionOrchestrator().handle_submission(**scope, attempt_id="a",
        q_id="Q07", selected_option="A", latency_s=1)
    original = review_service._narrative
    def interleave(*args):
        monkeypatch.setattr(review_service, "_narrative", original)
        review_service.build_student_review(**scope)
        return original(*args)
    monkeypatch.setattr(review_service, "_narrative", interleave)
    with pytest.raises(ReviewConflict):
        review_service.build_student_review(**scope)
    assert db.ReviewPlan.objects.count() == db.ReviewReport.objects.count() == 1
    assert db.Attempt.objects.get().reviewed_in_id == db.ReviewReport.objects.get().pk


def test_review_never_calls_model_and_prioritizes_current_state(course):
    from app.modules.resolver import review_service
    scope = dict(student_id="s01", class_id="cls_01")
    DefaultSubmissionOrchestrator().handle_submission(**scope, attempt_id="wrong",
        q_id="Q07", selected_option="B", latency_s=1)
    class UnavailableModel:
        def generate_json(self, **kwargs):
            pytest.fail("复盘调用了模型")
    report, _ = review_service.build_student_review(**scope, llm=UnavailableModel())
    assert report.summary["wrong"] == 1
    assert "优先练习待消解知识点" in report.narrative_md
    recommendations = {
        "BLOCKED": "恢复练习",
        "STUBBORN": "主动申请再测",
        "PENDING": "优先练习待消解",
        "RESOLVED": "安排回访",
    }
    for state, expected in recommendations.items():
        summary = dict.fromkeys(recommendations, 0)
        summary.update(attempts=1, wrong=1)
        summary[state] = 1
        narrative = review_service._narrative(summary, [], [])
        assert expected in narrative
        assert narrative == review_service._narrative(summary, [], [])


@pytest.mark.parametrize(("invalid", "repeats"), [(0, 1), (3, 1), (0, 20)])
def test_review_collects_five_verified_mistakes_and_reuses_source(monkeypatch, invalid, repeats):
    from types import SimpleNamespace as Record
    from app.modules import resolver

    loads = []
    def load(document_id, pages):
        loads.append((document_id, pages))
        return [Record(raw_text="可核对的原文")]

    monkeypatch.setattr(resolver.block_store, "load_source_blocks", load)
    monkeypatch.setattr(resolver.DefaultAnchorLocator, "locate_quote",
        lambda self, quote, blocks: Record(is_student_ready=True, page=5, quote=quote))
    kps = {str(i): Record(title=str(i)) for i in range(20)}
    def attempts():
        for i in range(20):
            if i == invalid + 5:
                pytest.fail("已收满五条错因，仍继续扫描")
            question = Record(pk=str(i), kp_id=str(i),
                evidence={"match": "exact", "document_id": "doc", "page": 5, "quote": "原文"},
                options=Record(all=lambda: [Record(option_id="B", why_wrong="错因" if i >= invalid else "")]))
            for _ in range(repeats):
                yield Record(is_correct=False, question=question, answer="B")

    result = resolver.review_service._verified_mistakes(attempts(), kps)
    assert [entry["title"] for entry in result] == [str(i) for i in range(invalid, invalid + 5)]
    assert loads == [("doc", [5])]


def test_report_read_only_and_durable_approval(course, client):
    client.force_login(db.User.objects.get(pk="t01"))
    base = "/teacher/classes/cls_01/"
    for _ in range(2):
        assert client.get(base + "report/").status_code == 200
    assert db.ClassReport.objects.count() == 0
    response = client.post(base + "questions/Q07/review/",
                           {"decision": "approved", "note": "已查原文"})
    assert response.status_code == 302
    assert db.QuestionReview.objects.get().note == "已查原文"
    assert "已抽检合格" in client.get(response.url).content.decode()


def test_malformed_upload_cleans_staging(course, client, tmp_path, settings):
    from django.core.files.uploadedfile import SimpleUploadedFile
    settings.COURSEWARE_ROOT = tmp_path
    client.force_login(db.User.objects.get(pk="t01"))
    for name in ("lesson.exe.pdf", "lesson.pptx"):
        assert client.post("/teacher/classes/cls_01/documents/",
            {"file": SimpleUploadedFile(name, b"invalid")}).status_code == 400
    assert not db.BuildJob.objects.exists()
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_revisit_wrong_http(course, client, monkeypatch):
    from app.ui import student
    doc = db.Document.objects.create(document_id="doc_01", classroom_id="cls_01",
        course_id="c1", file_type="pdf", version=1, original_name="lesson.pdf",
        stored_path="private/lesson.pdf", file_size=20, uploaded_by_id="t01")
    db.DocumentBlock.objects.create(document=doc, page=5, block_id="p5-b2",
        raw_text="训练与验证", norm_text="训练与验证")
    llm = MockLLM()
    svc = DefaultSubmissionOrchestrator(llm=llm)
    monkeypatch.setattr(student, "submission_orchestrator", svc)
    client.force_login(db.User.objects.get(pk="s01"))
    base = "/student/classes/cls_01/"
    def post(q, name, answer, assignment=""):
        return client.post(base + f"questions/{q}/submit/", {"attempt_id": name,
            "selected_option": answer, "variant_assignment_id": assignment})
    assert post("Q07", "init", "B").status_code == 200
    for step, option in enumerate(["A", "C"]):
        item = db.WrongItem.objects.get()
        start = client.get(base + f"wrong-items/{item.pk}/continue/")
        assert start.status_code == 302
        if step:
            assert "revisit=1" in start.url
            assert 'name="revisit"' in client.get(start.url).content.decode()
        llm.responses["A2"] = {"question": question_payload(stem=f"练习{step}情境？", quote="训练与验证")}
        from tests.support import post_and_wait
        assert post_and_wait(client, start.url, {"revisit": str(step)}).status_code == 200
        assignment = db.VariantAssignment.objects.get(consumed=False)
        assert post(assignment.question_id, f"try{step}", option, assignment.pk).status_code == 200
        assert post(assignment.question_id, f"duplicate{step}", option, assignment.pk).status_code == 409
    item.refresh_from_db()
    assert (item.state, item.cycle_no, item.variant_count) == ("PENDING", 2, 0)
    e = db.WrongEvent.objects.last()
    assert (e.type, e.before_state, e.after_state, e.question_ref) == (
        "REOPEN", "RESOLVED", "PENDING", assignment.question_id)
    assert db.Attempt.objects.count() == 3
    assert not db.VariantAssignment.objects.filter(consumed=True, revoked=True).exists()

def test_invalid_assignment_quarantined_without_grading(course):
    svc = DefaultSubmissionOrchestrator()
    scope = dict(student_id="s01", class_id="cls_01")
    svc.handle_submission(**scope, attempt_id="a", q_id="Q07", selected_option="C", latency_s=1)
    original = course.pk
    course.pk = "bad-variant"
    course.variant_of_id = original
    course.variant_axis = "context"
    course.save(force_insert=True)
    for opt in db.QuestionOption.objects.filter(question_id=original):
        opt.pk = None
        opt.question = course
        opt.save(force_insert=True)
    assignment = db.VariantAssignment.objects.create(assignment_id="bad",
        wrong=db.WrongItem.objects.get(), question=course, kind="recovery")
    with pytest.raises(ValueError, match="已撤销"):
        svc.handle_submission(**scope, attempt_id="b", q_id=course.pk,
            selected_option="C", latency_s=1, variant_assignment_id=assignment.pk)
    assignment.refresh_from_db()
    assert assignment.revoked and not assignment.consumed
    assert db.Attempt.objects.count() == 1
    assert db.WrongItem.objects.get().state == "BLOCKED"
    assert db.WrongEvent.objects.last().question_ref == course.pk
