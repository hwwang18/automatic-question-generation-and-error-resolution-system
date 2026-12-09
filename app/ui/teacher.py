"""[成员甲] 教师端业务逻辑与 Django/HTMX 视图层。

职责与权限边界（对应《项目概述》§3.3.3–§3.3.4）：
1. 所有操作先经乙提供的 AuthService 校验 role='teacher' 与班级归属（越权返回 404）；
2. 上传仅接受 .pptx 和 .pdf，旧版 .ppt 返回明确转换提示，原件保存到私有目录；
3. 任务状态页支持 HTMX 2 秒局部轮询（终态自动停止）；
4. 题目抽检支持记录合格或退回（status='rejected'），历史作答继续保留；
5. 班级聚合报告直接调用丙提供的 ReviewAndReportService.build_class_report。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal, Optional, Protocol
import uuid

from app.core.interfaces import AuthService, ReviewAndReportService
from app.core.schemas import (
    BuildJob,
    ClassReport,
    Classroom,
    DocumentType,
    Question,
    UserAccount,
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
_SAFE_FILENAME_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


class UploadValidationError(ValueError):
    """上传课件格式或大小不合法时抛出。"""


@dataclass(frozen=True)
class StoredDocument:
    document_id: str
    class_id: str
    course_id: str
    original_filename: str
    file_type: DocumentType
    storage_path: Path
    size_bytes: int


class TeacherRepository(Protocol):
    """教师端数据访问接口（由 Django ORM 适配器或内存测试实现）。"""

    def list_teacher_classes(self, teacher_id: str) -> list[Classroom]:
        ...

    def create_document_and_job(self, doc: StoredDocument) -> BuildJob:
        ...

    def get_document(self, class_id: str, document_id: str) -> Optional[StoredDocument]:
        ...

    def get_job(self, class_id: str, job_id: str) -> Optional[BuildJob]:
        ...

    def retry_job(self, class_id: str, job_id: str) -> BuildJob:
        ...

    def list_class_questions(self, class_id: str) -> list[Question]:
        ...

    def record_question_review(
        self,
        *,
        class_id: str,
        q_id: str,
        decision: Literal["approved", "rejected"],
        reviewer_id: str,
        note: str = "",
    ) -> Optional[Question]:
        ...


def validate_upload_file(filename: str, size_bytes: int) -> DocumentType:
    """校验上传课件类型与大小；旧版 .ppt 给出明确转换提示。"""
    if not filename or "." not in filename:
        raise UploadValidationError("文件名缺少扩展名，请上传 .pptx 或 .pdf 课件。")

    ext = Path(filename).suffix.lower()
    if ext == ".ppt":
        raise UploadValidationError("暂不支持旧版 .ppt 格式，请先另存为 .pptx 后再上传。")
    if ext not in (".pptx", ".pdf"):
        raise UploadValidationError(f"不支持的文件格式 {ext}，仅支持 .pptx 或有文字层的 .pdf。")
    if size_bytes <= 0:
        raise UploadValidationError("上传文件为空，请检查后重试。")
    if size_bytes > MAX_UPLOAD_BYTES:
        raise UploadValidationError(
            f"文件超过大小上限（{MAX_UPLOAD_BYTES // (1024 * 1024)} MB）。"
        )
    return "pptx" if ext == ".pptx" else "pdf"


def save_private_upload(
    *,
    upload_root: Path,
    class_id: str,
    course_id: str,
    original_filename: str,
    content: bytes,
) -> StoredDocument:
    """将课件原件安全保存到服务器私有目录（按 class_id 分目录、生成唯一版本 ID）。"""
    file_type = validate_upload_file(original_filename, len(content))
    doc_id = f"doc_{uuid.uuid4().hex[:12]}"
    safe_name = _SAFE_FILENAME_RE.sub("_", Path(original_filename).name)
    target_dir = upload_root / class_id
    target_dir.mkdir(parents=True, exist_ok=True)
    storage_path = target_dir / f"{doc_id}_{safe_name}"
    storage_path.write_bytes(content)

    return StoredDocument(
        document_id=doc_id,
        class_id=class_id,
        course_id=course_id,
        original_filename=original_filename,
        file_type=file_type,
        storage_path=storage_path,
        size_bytes=len(content),
    )


def is_htmx_request(headers: dict[str, str]) -> bool:
    """判断请求是否来自 HTMX 局部刷新。"""
    for k, v in headers.items():
        if k.lower() == "hx-request" and str(v).lower() == "true":
            return True
    return False


class TeacherController:
    """教师端无框架核心控制器（便于独立单测，Django 视图直接薄封装调用）。"""

    def __init__(
        self,
        *,
        auth: AuthService,
        repo: TeacherRepository,
        report_service: ReviewAndReportService,
        upload_root: Path,
    ) -> None:
        self.auth = auth
        self.repo = repo
        self.report_service = report_service
        self.upload_root = upload_root

    def get_dashboard_context(self, user: UserAccount) -> dict:
        self.auth.assert_role(user, "teacher")
        classes = self.repo.list_teacher_classes(user.user_id)
        return {"user": user, "classes": classes}

    def handle_upload(
        self,
        user: UserAccount,
        class_id: str,
        *,
        filename: str,
        content: bytes,
    ) -> BuildJob:
        self.auth.assert_role(user, "teacher")
        classroom = self.auth.get_authorized_class(user, class_id)
        stored = save_private_upload(
            upload_root=self.upload_root,
            class_id=classroom.class_id,
            course_id=classroom.course_id,
            original_filename=filename,
            content=content,
        )
        return self.repo.create_document_and_job(stored)

    def get_download_document(
        self,
        user: UserAccount,
        class_id: str,
        document_id: str,
    ) -> StoredDocument:
        self.auth.assert_role(user, "teacher")
        self.auth.get_authorized_class(user, class_id)
        doc = self.repo.get_document(class_id, document_id)
        if doc is None or not doc.storage_path.exists():
            raise LookupError("课件不存在或无访问权限")
        return doc

    def get_job_view(
        self,
        user: UserAccount,
        class_id: str,
        job_id: str,
        *,
        htmx: bool = False,
    ) -> tuple[str, dict]:
        self.auth.assert_role(user, "teacher")
        classroom = self.auth.get_authorized_class(user, class_id)
        job = self.repo.get_job(class_id, job_id)
        if job is None:
            raise LookupError("建库任务不存在或无访问权限")
        template = (
            "teacher/partials/job_status_card.html"
            if htmx
            else "teacher/job_detail.html"
        )
        return template, {
            "classroom": classroom,
            "job": job,
            "should_poll": job.status in ("queued", "running"),
        }

    def handle_retry_job(
        self,
        user: UserAccount,
        class_id: str,
        job_id: str,
    ) -> BuildJob:
        self.auth.assert_role(user, "teacher")
        self.auth.get_authorized_class(user, class_id)
        job = self.repo.get_job(class_id, job_id)
        if job is None:
            raise LookupError("建库任务不存在或无访问权限")
        if job.status not in ("failed", "interrupted"):
            raise ValueError(f"任务当前状态为 {job.status}，无需重试")
        return self.repo.retry_job(class_id, job_id)

    def get_questions_context(self, user: UserAccount, class_id: str) -> dict:
        self.auth.assert_role(user, "teacher")
        classroom = self.auth.get_authorized_class(user, class_id)
        questions = self.repo.list_class_questions(class_id)
        return {"classroom": classroom, "questions": questions}

    def handle_review_question(
        self,
        user: UserAccount,
        class_id: str,
        q_id: str,
        *,
        decision: Literal["approved", "rejected"],
        note: str = "",
    ) -> tuple[str, dict]:
        self.auth.assert_role(user, "teacher")
        classroom = self.auth.get_authorized_class(user, class_id)
        updated = self.repo.record_question_review(
            class_id=class_id,
            q_id=q_id,
            decision=decision,
            reviewer_id=user.user_id,
            note=note,
        )
        if updated is None:
            raise LookupError("题目不存在或不属于该班级")
        return "teacher/partials/question_row.html", {
            "classroom": classroom,
            "q": updated,
            "last_decision": decision,
        }

    def get_class_report_context(self, user: UserAccount, class_id: str) -> dict:
        self.auth.assert_role(user, "teacher")
        classroom = self.auth.get_authorized_class(user, class_id)
        report: ClassReport = self.report_service.build_class_report(class_id=class_id)
        return {"classroom": classroom, "report": report}
