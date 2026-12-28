"""教师端控制器、上传校验、HTMX 模板路由与抽检退回独立单元测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

import pytest

from app.core.schemas import (
    Anchor,
    BuildJob,
    ClassReport,
    Classroom,
    Option,
    PolicyConfig,
    Question,
    ReviewPlan,
    ReviewReport,
    Role,
    UserAccount,
)
from app.ui.teacher import (
    StoredDocument,
    TeacherController,
    UploadValidationError,
    is_htmx_request,
    validate_upload_file,
)


class _StubAuth:
    def __init__(self, allowed_class: Classroom) -> None:
        self.allowed_class = allowed_class

    def assert_role(self, user: UserAccount, required_role: Role) -> None:
        if user.role != required_role:
            raise PermissionError("403")

    def get_authorized_class(self, user: UserAccount, class_id: str) -> Classroom:
        if class_id != self.allowed_class.class_id or user.user_id != self.allowed_class.teacher_id:
            raise LookupError("404")
        return self.allowed_class

    def assert_student_question_access(self, user: UserAccount, class_id: str, q_id: str) -> Question:
        raise NotImplementedError


class _StubTeacherRepo:
    def __init__(self, classroom: Classroom, question: Question) -> None:
        self.classroom = classroom
        self.docs: dict[str, StoredDocument] = {}
        self.jobs: dict[str, BuildJob] = {}
        self.questions: dict[str, Question] = {question.q_id: question}

    def list_teacher_classes(self, teacher_id: str) -> list[Classroom]:
        return [self.classroom] if teacher_id == self.classroom.teacher_id else []

    def create_document_and_job(self, doc: StoredDocument, *, uploaded_by_id: str = "") -> BuildJob:
        self.docs[doc.document_id] = doc
        now = datetime.now(timezone.utc)
        job = BuildJob(
            job_id=f"job_{len(self.jobs) + 1}",
            document_id=doc.document_id,
            class_id=doc.class_id,
            course_id=doc.course_id,
            file_type=doc.file_type,
            status="queued",
            progress_stage="queued",
            created_at=now,
            updated_at=now,
        )
        self.jobs[job.job_id] = job
        return job

    def get_document(self, class_id: str, document_id: str) -> Optional[StoredDocument]:
        doc = self.docs.get(document_id)
        return doc if doc and doc.class_id == class_id else None

    def get_job(self, class_id: str, job_id: str) -> Optional[BuildJob]:
        job = self.jobs.get(job_id)
        return job if job and job.class_id == class_id else None

    def retry_job(self, class_id: str, job_id: str) -> BuildJob:
        job = self.jobs[job_id]
        job.status = "queued"
        job.progress_stage = "queued"
        job.error_message = ""
        return job

    def list_class_questions(self, class_id: str) -> list[Question]:
        return list(self.questions.values())

    def record_question_review(
        self,
        *,
        class_id: str,
        q_id: str,
        decision: Literal["approved", "rejected"],
        reviewer_id: str,
        note: str = "",
    ) -> Optional[Question]:
        q = self.questions.get(q_id)
        if q is None:
            return None
        if decision == "rejected":
            q = q.model_copy(update={"status": "rejected"})
            self.questions[q_id] = q
        return q


class _StubReportService:
    def build_student_review(self, *, student_id: str, class_id: str, policy: Optional[PolicyConfig] = None, llm=None) -> tuple[ReviewReport, ReviewPlan]:
        raise NotImplementedError

    def build_class_report(self, *, class_id: str, policy: Optional[PolicyConfig] = None) -> ClassReport:
        return ClassReport(
            class_report_id="cr_01",
            class_id=class_id,
            course_id="c1",
            generated_at=datetime.now(timezone.utc),
            students=30,
            kp_weakness=[{"kp_id": "K01", "title": "过拟合", "unresolved_rate": 0.4, "stubborn_rate": 0.1, "top_wrong_option": "C", "pages": [5]}],
            item_quality={"needs_review": 1, "rejected": 0, "blocked": 0},
        )


def _setup_controller(tmp_path: Path):
    teacher = UserAccount(user_id="t01", username="teacher1", display_name="张老师", role="teacher")
    student = UserAccount(user_id="s01", username="stu1", display_name="李同学", role="student")
    cls = Classroom(class_id="cls_01", course_id="c1", name="软件工程 1 班", teacher_id="t01", student_ids=["s01"])
    q = Question(
        q_id="Q01",
        kp_id="K01",
        stem="测试题干",
        options=[
            Option(id="A", text="正确", why_wrong=None),
            Option(id="B", text="错1", why_wrong="原因1"),
            Option(id="C", text="错2", why_wrong="原因2"),
            Option(id="D", text="错3", why_wrong="原因3"),
        ],
        answer="A",
        evidence=Anchor(document_id="doc_1", page=1, block_id="p1-b1", start=0, end=4, quote="测试原文", match="exact"),
        difficulty=0.5,
        status="active",
    )
    repo = _StubTeacherRepo(cls, q)
    ctrl = TeacherController(
        auth=_StubAuth(cls),
        repo=repo,
        report_service=_StubReportService(),
        upload_root=tmp_path / "private_uploads",
    )
    return ctrl, repo, teacher, student


def test_upload_validation_rules() -> None:
    assert validate_upload_file("ch1.pptx", 1024) == "pptx"
    assert validate_upload_file("ch1.PDF", 2048) == "pdf"

    with pytest.raises(UploadValidationError, match="另存为 .pptx"):
        validate_upload_file("legacy.ppt", 1024)

    with pytest.raises(UploadValidationError, match="不支持的文件格式"):
        validate_upload_file("malware.exe", 1024)

    with pytest.raises(UploadValidationError, match="为空"):
        validate_upload_file("empty.pdf", 0)


def test_teacher_upload_download_htmx_poll_and_review(tmp_path: Path) -> None:
    ctrl, repo, teacher, student = _setup_controller(tmp_path)

    # 学生越权访问教师上传 -> 403
    with pytest.raises(PermissionError):
        ctrl.handle_upload(student, "cls_01", filename="a.pptx", content=b"PK\x03\x04")

    # 教师访问非负责班级 -> 404
    with pytest.raises(LookupError):
        ctrl.get_class_report_context(teacher, "cls_other")

    # 正常上传 -> 落盘到私有目录并创建 queued 任务
    job = ctrl.handle_upload(teacher, "cls_01", filename="第1章.pptx", content=b"PK\x03\x04demo")
    assert job.status == "queued"
    doc = ctrl.get_download_document(teacher, "cls_01", job.document_id)
    assert doc.storage_path.exists()

    # 普通请求 vs HTMX 轮询切换不同模板，且 queued 状态下 should_poll=True
    full_tpl, ctx = ctrl.get_job_view(teacher, "cls_01", job.job_id, htmx=False)
    assert full_tpl == "teacher/job_detail.html"
    assert ctx["should_poll"] is True

    assert is_htmx_request({"HX-Request": "true"})
    partial_tpl, _ = ctrl.get_job_view(teacher, "cls_01", job.job_id, htmx=True)
    assert partial_tpl == "teacher/partials/job_status_card.html"

    # 仅 failed/interrupted 允许重试
    with pytest.raises(ValueError, match="无需重试"):
        ctrl.handle_retry_job(teacher, "cls_01", job.job_id)

    repo.jobs[job.job_id].status = "failed"
    retried = ctrl.handle_retry_job(teacher, "cls_01", job.job_id)
    assert retried.status == "queued"

    # 抽检退回 -> 返回局部行模板，题目状态变为 rejected
    row_tpl, row_ctx = ctrl.handle_review_question(teacher, "cls_01", "Q01", decision="rejected")
    assert row_tpl == "teacher/partials/question_row.html"
    assert row_ctx["q"].status == "rejected"

    # 班级聚合报告正常透传丙的服务结果
    rep_ctx = ctrl.get_class_report_context(teacher, "cls_01")
    assert rep_ctx["report"].students == 30
    assert rep_ctx["report"].kp_weakness[0]["top_wrong_option"] == "C"
