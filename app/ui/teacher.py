"""[成员甲] 教师端业务逻辑、Django ORM 适配器与 Django/HTMX 视图层。

职责与权限边界（对应《项目概述》§3.3.3–§3.3.4）：
1. 所有操作先经乙提供的 AuthService 校验 role='teacher' 与班级归属（越权返回 404）；
2. 上传仅接受 .pptx 和 .pdf，旧版 .ppt 返回明确转换提示，原件保存到私有目录；
3. 任务状态页支持 HTMX 2 秒局部轮询（终态自动停止）；
4. 题目抽检支持记录合格或退回（status='rejected'），历史作答继续保留；
5. 班级聚合报告直接调用丙提供的 ReviewAndReportService.build_class_report；
6. 导出 ``urlpatterns``，供 ``app/ui/urls.py`` 自动挂载到 ``/teacher/``。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal, Optional, Protocol
import uuid
import zipfile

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

    def create_document_and_job(
        self, doc: StoredDocument, *, uploaded_by_id: str = ""
    ) -> BuildJob:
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
    if any(ext.lower() in {".exe", ".bat", ".cmd", ".js", ".ps1", ".sh", ".com"}
           for ext in Path(filename).suffixes[:-1]):
        raise UploadValidationError("不支持带可执行文件扩展名的课件。")
    if size_bytes <= 0:
        raise UploadValidationError("上传文件为空，请检查后重试。")
    if size_bytes > MAX_UPLOAD_BYTES:
        raise UploadValidationError(
            f"文件超过大小上限（{MAX_UPLOAD_BYTES // (1024 * 1024)} MB）。"
        )
    return "pptx" if ext == ".pptx" else "pdf"


def _check_container(path: Path, file_type: str) -> None:
    if file_type == "pdf":
        with path.open("rb") as source:
            if b"%PDF-" not in source.read(1024):
                raise UploadValidationError("文件内容不是 PDF。")
        return
    try:
        with zipfile.ZipFile(path) as package:
            entries = package.infolist()
            if len(entries) > 10000 or sum(e.file_size for e in entries) > 256 * 1024**2:
                raise UploadValidationError("PPTX 展开后超出处理上限。")
            if any(e.flag_bits & 1 for e in entries):
                raise UploadValidationError("请先解除课件加密。")
            if not {"[Content_Types].xml", "ppt/presentation.xml"} <= set(package.namelist()):
                raise UploadValidationError("PPTX 缺少必要的演示文稿结构。")
    except zipfile.BadZipFile as exc:
        raise UploadValidationError("PPTX 文件损坏或已加密。") from exc


def save_private_upload(
    *,
    upload_root: Path,
    class_id: str,
    course_id: str,
    original_filename: str,
    content,
) -> StoredDocument:
    """将课件原件安全保存到服务器私有目录（按 class_id 分目录、生成唯一版本 ID）。"""
    stream = hasattr(content, "chunks")
    size = content.size if stream else len(content)
    file_type = validate_upload_file(original_filename, size)
    doc_id = f"doc_{uuid.uuid4().hex[:12]}"
    safe_name = _SAFE_FILENAME_RE.sub("_", Path(original_filename).stem)[:60] + "." + file_type
    target_dir = (upload_root / class_id).resolve()
    if target_dir.parent != upload_root.resolve():
        raise UploadValidationError("课件目录无效。")
    target_dir.mkdir(parents=True, exist_ok=True)
    storage_path = target_dir / f"{doc_id}_{safe_name}"
    written = 0
    target_file = storage_path.open("xb")
    try:
        with target_file as target:
            for chunk in content.chunks() if stream else (content,):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise UploadValidationError("文件超过大小上限")
                target.write(chunk)
        if written != size:
            raise UploadValidationError("上传不完整，请重新上传")
        if stream:
            _check_container(storage_path, file_type)
    except Exception:
        storage_path.unlink(missing_ok=True)
        raise

    return StoredDocument(
        document_id=doc_id,
        class_id=class_id,
        course_id=course_id,
        original_filename=original_filename,
        file_type=file_type,
        storage_path=storage_path,
        size_bytes=written,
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
        # 注意：不能用 "user" 作为键，否则会覆盖 Django 模板上下文里的
        # request.user，导致 base.html 中 user.is_authenticated 恒为假，
        # 「退出登录」按钮不渲染。
        return {"account": user, "classes": classes}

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
        try:
            return self.repo.create_document_and_job(stored, uploaded_by_id=user.user_id)
        except Exception:
            stored.storage_path.unlink(missing_ok=True)
            raise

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


# ---------------------------------------------------------------------------
# Django ORM 适配器与 Web 视图（自动挂载到 /teacher/）
# ---------------------------------------------------------------------------

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Max
from django.utils import timezone
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
)
from django.shortcuts import redirect, render
from django.urls import path
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, teacher_required
from app.core.ids import new_id
from app.db import models as db
from app.modules.resolver import review_service

def _job_to_schema(row: db.BuildJob) -> BuildJob:
    return BuildJob(
        job_id=row.pk,
        document_id=row.document_id,
        class_id=row.classroom_id,
        course_id=row.course_id,
        file_type=row.document.file_type,
        diagnostics=row.diagnostics,
        run_token=row.run_token,
        retry_count=row.retry_count,
        status=row.status,
        progress_stage=row.progress_stage,
        kp_count=row.kp_count,
        active_question_count=row.active_question_count,
        needs_review_count=row.needs_review_count,
        error_message=row.error_message,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )

class DjangoTeacherRepository:
    """基于 Django ORM 的教师端仓储实现。"""

    def list_teacher_classes(self, teacher_id: str) -> list[Classroom]:
        rows = db.Classroom.objects.filter(teacher_id=teacher_id).order_by("class_id")
        return [row.to_schema() for row in rows]

    def create_document_and_job(
        self, doc: StoredDocument, *, uploaded_by_id: str = ""
    ) -> BuildJob:
        with transaction.atomic():
            last_ver = (
                db.Document.objects.filter(
                    classroom_id=doc.class_id,
                    original_name=doc.original_filename,
                ).aggregate(m=Max("version"))["m"]
                or 0
            )
            doc_row = db.Document.objects.create(
                document_id=doc.document_id,
                classroom_id=doc.class_id,
                course_id=doc.course_id,
                file_type=doc.file_type,
                version=last_ver + 1,
                original_name=doc.original_filename,
                stored_path=str(doc.storage_path),
                file_size=doc.size_bytes,
                uploaded_by_id=uploaded_by_id,
            )
            job_row = db.BuildJob.objects.create(
                job_id=new_id("job_"),
                document=doc_row,
                classroom_id=doc.class_id,
                course_id=doc.course_id,
                status=db.BuildJobStatus.QUEUED,
                progress_stage="queued",
            )
        job_row.document = doc_row
        return _job_to_schema(job_row)

    def get_document(self, class_id: str, document_id: str) -> Optional[StoredDocument]:
        row = db.Document.objects.filter(
            pk=document_id, classroom_id=class_id
        ).first()
        if row is None:
            return None
        return StoredDocument(
            document_id=row.pk,
            class_id=row.classroom_id,
            course_id=row.course_id,
            original_filename=row.original_name,
            file_type=row.file_type,
            storage_path=Path(row.stored_path),
            size_bytes=row.file_size,
        )

    def get_job(self, class_id: str, job_id: str) -> Optional[BuildJob]:
        row = (
            db.BuildJob.objects.select_related("document")
            .filter(pk=job_id, classroom_id=class_id)
            .first()
        )
        return _job_to_schema(row) if row is not None else None

    def retry_job(self, class_id: str, job_id: str) -> BuildJob:
        changed = db.BuildJob.objects.filter(pk=job_id, classroom_id=class_id,
            status__in=["failed", "interrupted"], retry_count__lt=3).update(
            status="queued", progress_stage="queued", error_message="", run_token="",
            retry_count=F("retry_count") + 1, updated_at=timezone.now())
        if not changed:
            raise ValueError("任务状态已变化或已达到三次人工重试上限")
        return self.get_job(class_id, job_id)

    def list_class_questions(self, class_id: str) -> list[Question]:
        rows = (
            db.Question.objects.filter(kp__classroom_id=class_id)
            .select_related("kp")
            .prefetch_related("options")
            .order_by("kp_id", "q_id")
        )
        return [row.to_schema() for row in rows]

    def record_question_review(
        self,
        *,
        class_id: str,
        q_id: str,
        decision: Literal["approved", "rejected"],
        reviewer_id: str,
        note: str = "",
    ) -> Optional[Question]:
        with transaction.atomic():
            row = (
                db.Question.objects.select_related("kp")
                .prefetch_related("options")
                .filter(pk=q_id, kp__classroom_id=class_id)
                .first()
            )
            if row is None:
                return None
            if row.status != "active":
                raise ValueError("只允许抽检已开放题目，待复核题需重新校验")
            if decision == "rejected":
                row.status = db.QuestionStatus.REJECTED
                row.save(update_fields=["status", "updated_at"])
                row.assignments.filter(consumed=False).update(revoked=True)
            db.QuestionReview.objects.create(question=row, reviewer_id=reviewer_id,
                decision=decision, note=note[:1000])
            return row.to_schema()

def _get_controller() -> TeacherController:
    upload_root = Path(getattr(settings, "COURSEWARE_ROOT", Path("data/courseware")))
    return TeacherController(
        auth=auth_service,
        repo=DjangoTeacherRepository(),
        report_service=review_service,
        upload_root=upload_root,
    )

@teacher_required
@require_GET
def dashboard(request):
    account = current_account(request)
    ctx = _get_controller().get_dashboard_context(account)
    return render(request, "teacher/dashboard.html", ctx)

@teacher_required
@require_POST
def upload_document(request, class_id: str):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    uploaded = request.FILES.get("file")
    if uploaded is None:
        return HttpResponseBadRequest("请选择要上传的 .pptx 或 .pdf 课件文件。")
    try:
        job = _get_controller().handle_upload(
            account,
            class_id,
            filename=uploaded.name,
            content=uploaded,
        )
    except UploadValidationError as exc:
        return HttpResponseBadRequest(str(exc))
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    except PermissionError as exc:
        raise PermissionDenied(str(exc)) from exc
    return redirect("teacher_job_status", class_id=class_id, job_id=job.job_id)

@teacher_required
@require_GET
def download_document(request, class_id: str, document_id: str):
    account = current_account(request)
    try:
        doc = _get_controller().get_download_document(account, class_id, document_id)
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    return FileResponse(
        doc.storage_path.open("rb"),
        as_attachment=True,
        filename=doc.original_filename,
    )

@teacher_required
@require_GET
def job_status(request, class_id: str, job_id: str):
    account = current_account(request)
    htmx = is_htmx_request(dict(request.headers))
    try:
        template, ctx = _get_controller().get_job_view(
            account, class_id, job_id, htmx=htmx
        )
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    return render(request, template, ctx)

@teacher_required
@require_POST
def retry_job(request, class_id: str, job_id: str):
    account = current_account(request)
    try:
        _get_controller().handle_retry_job(account, class_id, job_id)
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    except ValueError as exc:
        return HttpResponse(str(exc), status=409)
    return redirect("teacher_job_status", class_id=class_id, job_id=job_id)

@teacher_required
@require_GET
def questions(request, class_id: str):
    account = current_account(request)
    ctx = _get_controller().get_questions_context(account, class_id)
    review_rows = (
        db.QuestionReview.objects.filter(question__kp__classroom_id=class_id)
        .order_by("created_at", "id")
        .values_list("question_id", "decision", "note")
    )
    approved_ids: set[str] = set()
    review_notes: dict[str, str] = {}
    active_ids = {q.q_id for q in ctx["questions"] if q.status == "active"}
    for q_id, decision, note in review_rows:
        if decision == "approved" and q_id in active_ids:
            approved_ids.add(q_id)
        if note:
            review_notes[q_id] = note
    ctx["approved_ids"] = approved_ids
    ctx["review_notes"] = review_notes
    for q in ctx["questions"]:
        q_note = review_notes.get(q.q_id, "")
        object.__setattr__(q, "latest_note", q_note)
    return render(request, "teacher/questions.html", ctx)

@teacher_required
@require_POST
def review_question(request, class_id: str, q_id: str):
    account = current_account(request)
    decision = request.POST.get("decision", "")
    if decision not in ("approved", "rejected"):
        return HttpResponseBadRequest("decision 必须为 approved 或 rejected")
    note = request.POST.get("note", "")
    try:
        template, ctx = _get_controller().handle_review_question(
            account,
            class_id,
            q_id,
            decision=decision,  # type: ignore[arg-type]
            note=note,
        )
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    except ValueError as exc:
        return HttpResponse(str(exc), status=409)
    ctx["saved_note"] = note
    object.__setattr__(ctx["q"], "latest_note", note)
    if is_htmx_request(dict(request.headers)):
        return render(request, template, ctx)
    return redirect("teacher_questions", class_id=class_id)

@teacher_required
@require_GET
def class_report(request, class_id: str):
    account = current_account(request)
    ctx = _get_controller().get_class_report_context(account, class_id)
    return render(request, "teacher/class_report.html", ctx)

urlpatterns = [
    path("", dashboard, name="teacher_dashboard"),
    path(
        "classes/<str:class_id>/documents/",
        upload_document,
        name="teacher_upload_document",
    ),
    path(
        "classes/<str:class_id>/documents/<str:document_id>/",
        download_document,
        name="teacher_download_document",
    ),
    path(
        "classes/<str:class_id>/jobs/<str:job_id>/",
        job_status,
        name="teacher_job_status",
    ),
    path(
        "classes/<str:class_id>/jobs/<str:job_id>/retry/",
        retry_job,
        name="teacher_retry_job",
    ),
    path(
        "classes/<str:class_id>/questions/",
        questions,
        name="teacher_questions",
    ),
    path(
        "classes/<str:class_id>/questions/<str:q_id>/review/",
        review_question,
        name="teacher_review_question",
    ),
    path(
        "classes/<str:class_id>/report/",
        class_report,
        name="teacher_class_report",
    ),
]
