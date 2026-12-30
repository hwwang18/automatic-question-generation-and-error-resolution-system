from io import BytesIO, StringIO

from tests.support import post_and_wait
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client
from pptx import Presentation

from app.core.llm import MockLLM
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db
from app.worker.runner import build_default_worker

QUOTE = "Overfitting means low training error and high validation error."


def content(kind):
    if kind == "pdf":
        # 生成单页文字层 PDF，测试环境只需仓库已声明的依赖。
        stream = f"BT /F1 12 Tf 72 720 Td ({QUOTE}) Tj ET"
        objects = [
            "<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        ]
        data = "%PDF-1.4\n"
        entries = ["0000000000 65535 f \n"]
        for num, obj in enumerate(objects, 1):
            entries.append(f"{len(data):010} 00000 n \n")
            data += f"{num} 0 obj\n{obj}\nendobj\n"
        offset = len(data)
        data += "xref\n0 6\n" + "".join(entries)
        data += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{offset}\n%%EOF\n"
        return data.encode("ascii")
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[1])
    slide.shapes.title.text = "Overfitting"
    slide.placeholders[1].text = QUOTE
    result = BytesIO()
    ppt.save(result)
    return result.getvalue()


def choice(stem):
    return {"stem": stem, "options": [
        {"id": "A", "text": "Overfitting", "why_wrong": None},
        {"id": "B", "text": "Underfitting", "why_wrong": "Training error is low"},
        {"id": "C", "text": "Normalization", "why_wrong": "This is preprocessing"},
        {"id": "D", "text": "Cross validation", "why_wrong": "This is evaluation"}],
        "answer": "A", "evidence_quote": QUOTE, "difficulty": 0.5}


@pytest.mark.parametrize("kind", ["pptx", "pdf"])
@pytest.mark.django_db(transaction=True)
def test_two_formats_complete_pipeline(demo_mode, kind, settings, tmp_path, monkeypatch):
    settings.COURSEWARE_ROOT = tmp_path / "courseware"
    settings.TRACE_DIR = tmp_path / "trace"
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    monkeypatch.setenv("LLM_MODE", "mock")
    call_command("seed_demo", stdout=StringIO())
    teacher, student = Client(), Client()
    teacher.force_login(db.User.objects.get(pk="t01"))
    student.force_login(db.User.objects.get(pk="s01"))
    response = teacher.post("/teacher/classes/cls_01/documents/", {
        "file": SimpleUploadedFile(f"lesson.{kind}", content(kind))})
    assert response.status_code == 302
    job = db.BuildJob.objects.get()
    llm = MockLLM(responses={
        "A1": {"items": [{"title": "Overfitting", "summary": "Different errors", "quote": QUOTE, "difficulty": 0.5, "kind": "definition"}]},
        "A2": {"questions": [choice("A model performs well in training but poorly on validation. What is this?")]},
        "A3": {"misconception": "Only training performance", "why_wrong": "Validation error is high", "evidence": QUOTE, "contrast": "Compare both errors", "hint": "Compare both datasets"},
    })
    assert build_default_worker(llm=llm, max_workers=1).run_once()
    job.refresh_from_db()
    assert job.status == "succeeded", (job.error_message, job.diagnostics)
    original = db.Question.objects.get(status="active")
    import app.ui.student as views
    llm.responses["A2"] = {"question": choice("A classifier has low training loss yet generalizes poorly. Which phenomenon fits?")}
    monkeypatch.setattr(views, "submission_orchestrator", DefaultSubmissionOrchestrator(llm=llm))
    assert student.get("/student/classes/cls_01/practice/").status_code == 302
    assert student.post(f"/student/classes/cls_01/questions/{original.pk}/submit/", {"selected_option": "B", "attempt_id": "first", "latency_s": "1"}).status_code == 200
    feedback = post_and_wait(student, "/student/classes/cls_01/attempts/first/followup/", HTTP_HX_REQUEST="true")
    assert feedback.status_code == 200
    explanation = db.Feedback.objects.get(attempt_id="first")
    assert not explanation.degraded and explanation.evidence["quote"] == QUOTE
    assert explanation.evidence["document_id"] == job.document_id
    assignment = db.VariantAssignment.objects.get()
    variant = assignment.question
    assert student.post(f"/student/classes/cls_01/questions/{variant.pk}/submit/", {"selected_option": "A", "attempt_id": "second", "latency_s": "1", "variant_assignment_id": assignment.pk}).status_code == 200
    assert db.WrongItem.objects.get().state == "RESOLVED"
    assert student.post("/student/classes/cls_01/review/generate/").status_code == 302
    assert student.get("/student/classes/cls_01/review/").status_code == 200
    assert teacher.post(f"/teacher/classes/cls_01/questions/{original.pk}/review/", {"decision": "rejected"}).status_code in (200, 302)
    original.refresh_from_db()
    assert original.status == "rejected"
    assert student.post(f"/student/classes/cls_01/questions/{original.pk}/submit/",
        {"selected_option": "B", "attempt_id": "third"}).status_code == 404
    assert not db.Attempt.objects.filter(pk="third").exists()
    assert db.Attempt.objects.filter(pk__in=["first", "second"]).count() == 2
