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
            "job_progress": _build_progress_info(job),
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

from urllib.parse import parse_qs, urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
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
from django.urls import path, reverse
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, teacher_required
from app.core.ids import new_id
from app.db import models as db
from app.modules.resolver import review_service
from app.services.publication import set_publication
from app.ui.registration import register
from app.ui.classrooms import create_class, manage_class

_BUILD_STEPS = (
    ("queued", "排队"),
    ("parsing", "解析"),
    ("extracting", "抽取"),
    ("authoring", "出题"),
    ("succeeded", "完成"),
)

_STAGE_BASE_PERCENT = {
    "queued": 8,
    "parsing": 22,
    "extracting": 48,
    "authoring": 70,
    "committing": 95,
    "succeeded": 100,
}

_STAGE_LABELS = {
    "queued": "排队等待建库 Worker 认领",
    "parsing": "正在解析课件文本与结构",
    "extracting": "正在抽取知识点并核验原文引文",
    "authoring": "正在并发生成并校验题目",
    "committing": "正在写入题库并开放合格题目",
    "succeeded": "建库完成",
    "failed": "建库失败",
    "interrupted": "建库被中断",
}


def _human_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _build_progress_info(job: BuildJob) -> dict:
    """计算严格单调递增的建库进度百分比与 5 步阶段条状态（禁止反复横跳）。"""
    diagnostics = job.diagnostics or {}
    raw_stage = job.progress_stage or job.status
    failure_stage = (diagnostics.get("failure") or {}).get("stage")

    effective_stage = raw_stage
    if job.status == "succeeded":
        effective_stage = "succeeded"
    elif job.status in ("failed", "interrupted"):
        if failure_stage in _STAGE_BASE_PERCENT:
            effective_stage = failure_stage
        elif raw_stage in _STAGE_BASE_PERCENT:
            effective_stage = raw_stage
        elif diagnostics.get("authoring"):
            effective_stage = "committing"
        elif diagnostics.get("authoring_progress") or diagnostics.get("extraction"):
            effective_stage = "authoring"
        elif diagnostics.get("parse"):
            effective_stage = "extracting"
        else:
            effective_stage = "parsing"

    percent = _STAGE_BASE_PERCENT.get(effective_stage, 8)
    stage_label = _STAGE_LABELS.get(job.status if job.status in ("failed", "interrupted", "succeeded") else effective_stage, raw_stage)

    authoring_prog = diagnostics.get("authoring_progress")
    if (
        effective_stage == "authoring"
        and isinstance(authoring_prog, dict)
        and int(authoring_prog.get("total") or 0) > 0
    ):
        done = max(0, int(authoring_prog.get("done") or 0))
        total = max(1, int(authoring_prog.get("total") or 1))
        done = min(done, total)
        percent = 55 + round(35 * done / total)
        if job.status == "running":
            stage_label = f"正在出题（{done}/{total} 个知识点）"

    if job.status == "succeeded":
        percent = 100
        bar_state = "succeeded"
    elif job.status == "failed":
        bar_state = "failed"
    elif job.status == "interrupted":
        bar_state = "interrupted"
    else:
        bar_state = "running"

    step_keys = [k for k, _ in _BUILD_STEPS]
    stage_for_step = "authoring" if effective_stage == "committing" else effective_stage
    active_idx = step_keys.index(stage_for_step) if stage_for_step in step_keys else 0

    steps = []
    for idx, (key, label) in enumerate(_BUILD_STEPS):
        if job.status == "succeeded":
            state = "done"
        elif job.status in ("failed", "interrupted"):
            if idx < active_idx:
                state = "done"
            elif idx == active_idx:
                state = "error"
            else:
                state = "pending"
        else:
            if idx < active_idx:
                state = "done"
            elif idx == active_idx:
                state = "active"
            else:
                state = "pending"
        steps.append({"key": key, "label": label, "state": state})

    return {
        "percent": max(0, min(100, percent)),
        "stage_label": stage_label,
        "bar_state": bar_state,
        "steps": steps,
    }


def _resolve_kp_doc_id(kp: db.KnowledgePoint) -> str:
    for src in kp.sources or []:
        if isinstance(src, dict) and src.get("document_id"):
            return str(src["document_id"])
    return ""


def _resolve_question_doc_id(q_row: db.Question, kp_doc_map: dict[str, str]) -> str:
    ev = q_row.evidence or {}
    if isinstance(ev, dict) and ev.get("document_id"):
        return str(ev["document_id"])
    return kp_doc_map.get(q_row.kp_id, "")


def _build_doc_question_index(class_id: str) -> dict:
    docs = list(db.Document.objects.filter(classroom_id=class_id).order_by("-created_at"))
    doc_map = {d.document_id: d for d in docs}

    kps = list(db.KnowledgePoint.objects.filter(classroom_id=class_id).order_by("kp_id"))
    kp_title_map: dict[str, str] = {}
    kp_doc_map: dict[str, str] = {}
    for kp in kps:
        kp_title_map[kp.kp_id] = kp.title
        kp_doc_map[kp.kp_id] = _resolve_kp_doc_id(kp)

    q_rows = list(
        db.Question.objects.filter(kp__classroom_id=class_id)
        .select_related("kp")
        .prefetch_related("options")
        .order_by("kp_id", "q_id")
    )
    q_doc_map: dict[str, str] = {}
    for q_row in q_rows:
        q_doc_map[q_row.q_id] = _resolve_question_doc_id(q_row, kp_doc_map)

    return {
        "docs": docs,
        "doc_map": doc_map,
        "kps": kps,
        "kp_title_map": kp_title_map,
        "kp_doc_map": kp_doc_map,
        "q_rows": q_rows,
        "q_doc_map": q_doc_map,
    }


def _attach_question_meta(q_schema: Question, *, q_doc_id: str, doc_map: dict, kp_title_map: dict, latest_note: str = "") -> None:
    doc = doc_map.get(q_doc_id)
    object.__setattr__(q_schema, "doc_id", q_doc_id)
    object.__setattr__(q_schema, "doc_name", doc.original_name if doc else "未关联课件")
    object.__setattr__(q_schema, "kp_title", kp_title_map.get(q_schema.kp_id, q_schema.kp_id))
    object.__setattr__(q_schema, "latest_note", latest_note)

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
            document__publication_enabled=True,
            status__in=["failed", "interrupted"], retry_count__lt=3).update(
            status="queued", progress_stage="queued", error_message="", run_token="",
            retry_count=F("retry_count") + 1, updated_at=timezone.now())
        if not changed:
            raise ValueError("课件已停用、任务状态已变化或已达到三次人工重试上限")
        return self.get_job(class_id, job_id)

    def list_class_questions(self, class_id: str) -> list[Question]:
        rows = (
            db.Question.objects.filter(kp__classroom_id=class_id)
            .select_related("kp")
            .prefetch_related("options")
            .order_by("kp_id", "q_id")
        )
        questions = []
        for row in rows:
            question = row.to_schema()
            object.__setattr__(question, "decision_reason", row.decision_reason)
            questions.append(question)
        return questions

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
    enriched_cards = []
    student_ids = set()
    totals = {
        "classes": len(ctx["classes"]),
        "students": 0,
        "docs": 0,
        "active_q": 0,
        "unreviewed_q": 0,
        "needs_review_q": 0,
    }
    recent_docs = []

    for cls in ctx["classes"]:
        cid = cls.class_id
        idx = _build_doc_question_index(cid)
        doc_count = len(idx["docs"])
        all_q_ids = [qr.q_id for qr in idx["q_rows"]]
        approved_ids = set(
            db.QuestionReview.objects.filter(
                question_id__in=all_q_ids, decision="approved"
            ).values_list("question_id", flat=True)
        ) if all_q_ids else set()

        active_q = sum(1 for qr in idx["q_rows"] if qr.status == "active")
        unreviewed_q = sum(
            1 for qr in idx["q_rows"] if qr.status == "active" and qr.q_id not in approved_ids
        )
        needs_review_q = sum(1 for qr in idx["q_rows"] if qr.status == "needs_review")

        student_ids.update(cls.student_ids)
        totals["docs"] += doc_count
        totals["active_q"] += active_q
        totals["unreviewed_q"] += unreviewed_q
        totals["needs_review_q"] += needs_review_q

        jobs_by_doc: dict[str, db.BuildJob] = {}
        doc_ids = [d.document_id for d in idx["docs"]]
        if doc_ids:
            for jr in (
                db.BuildJob.objects.select_related("document")
                .filter(classroom_id=cid, document_id__in=doc_ids)
                .order_by("-created_at")
            ):
                jobs_by_doc.setdefault(jr.document_id, jr)

        latest_job_row = next(iter(jobs_by_doc.values()), None)
        latest_job = _job_to_schema(latest_job_row) if latest_job_row else None

        kp_counts: dict[str, int] = {}
        for did in idx["kp_doc_map"].values():
            if did:
                kp_counts[did] = kp_counts.get(did, 0) + 1
        q_counts: dict[str, dict[str, int]] = {}
        for qr in idx["q_rows"]:
            did = idx["q_doc_map"].get(qr.q_id, "")
            if not did:
                continue
            b = q_counts.setdefault(did, {"active": 0, "needs_review": 0, "rejected": 0})
            if qr.status in b:
                b[qr.status] += 1

        for d in idx["docs"][:6]:
            jr = jobs_by_doc.get(d.document_id)
            js = _job_to_schema(jr) if jr else None
            cnt = q_counts.get(d.document_id, {"active": 0, "needs_review": 0, "rejected": 0})
            recent_docs.append({
                "doc": d,
                "cls": cls,
                "size_label": _human_file_size(d.file_size),
                "job": js,
                "progress": _build_progress_info(js) if js else None,
                "kp_count": kp_counts.get(d.document_id, 0),
                "active_q": cnt["active"],
                "needs_review_q": cnt["needs_review"],
            })

        enriched_cards.append({
            "cls": cls,
            "doc_count": doc_count,
            "active_q_count": active_q,
            "unreviewed_q_count": unreviewed_q,
            "needs_review_count": needs_review_q,
            "total_q_count": len(idx["q_rows"]),
            "latest_job": latest_job,
            "latest_job_progress": _build_progress_info(latest_job) if latest_job else None,
        })

    recent_docs.sort(key=lambda r: r["doc"].created_at, reverse=True)
    ctx["class_cards"] = enriched_cards
    selected = request.session.get("teacher_class_id")
    ctx["primary_card"] = next(
        (card for card in enriched_cards if card["cls"].class_id == selected),
        enriched_cards[0] if enriched_cards else None,
    )
    ctx["recent_docs"] = recent_docs[:6]
    totals["students"] = len(student_ids)
    ctx["totals"] = totals
    return render(request, "teacher/dashboard.html", ctx)


@teacher_required
@require_GET
def courseware(request, class_id: str):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    idx = _build_doc_question_index(class_id)
    docs = idx["docs"]
    doc_ids = [d.document_id for d in docs]

    jobs_by_doc: dict[str, db.BuildJob] = {}
    if doc_ids:
        for jr in (
            db.BuildJob.objects.select_related("document")
            .filter(classroom_id=class_id, document_id__in=doc_ids)
            .order_by("-created_at")
        ):
            jobs_by_doc.setdefault(jr.document_id, jr)

    kp_counts: dict[str, int] = {}
    for did in idx["kp_doc_map"].values():
        if did:
            kp_counts[did] = kp_counts.get(did, 0) + 1

    q_counts: dict[str, dict[str, int]] = {}
    for qr in idx["q_rows"]:
        did = idx["q_doc_map"].get(qr.q_id, "")
        if not did:
            continue
        bucket = q_counts.setdefault(did, {"active": 0, "needs_review": 0, "rejected": 0, "total": 0})
        bucket["total"] += 1
        if qr.status in bucket:
            bucket[qr.status] += 1

    doc_rows = []
    has_active_jobs = False
    for doc in docs:
        jr = jobs_by_doc.get(doc.document_id)
        job_schema = _job_to_schema(jr) if jr else None
        progress = _build_progress_info(job_schema) if job_schema else None
        if job_schema and job_schema.status in ("queued", "running"):
            has_active_jobs = True
        counts = q_counts.get(doc.document_id, {"active": 0, "needs_review": 0, "rejected": 0, "total": 0})
        doc_rows.append({
            "doc": doc,
            "size_label": _human_file_size(doc.file_size),
            "job": job_schema,
            "progress": progress,
            "kp_count": kp_counts.get(doc.document_id, 0),
            "active_q": counts["active"],
            "needs_review_q": counts["needs_review"],
            "rejected_q": counts["rejected"],
            "total_q": counts["total"],
        })

    ctx = {
        "classroom": classroom,
        "doc_rows": doc_rows,
        "has_active_jobs": has_active_jobs,
    }
    if is_htmx_request(dict(request.headers)) and request.GET.get("partial") == "1":
        return render(request, "teacher/partials/courseware_table.html", ctx)
    return render(request, "teacher/courseware.html", ctx)


@teacher_required
@require_POST
def publication(request, class_id: str, document_id: str):
    auth_service.get_authorized_class(current_account(request), class_id)
    value = request.POST.get("enabled")
    if value not in ("0", "1"):
        return HttpResponseBadRequest("请选择课件投放状态")
    set_publication(class_id, document_id, value == "1")
    messages.success(request, "课件已重新启用，已退回的题目和旧分配不会恢复。"
                     if value == "1" else "课件已停用，历史作答已保留。")
    return redirect("teacher_courseware", class_id=class_id)


@teacher_required
@require_POST
def deactivate_document(request, class_id: str, document_id: str):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    doc = db.Document.objects.filter(pk=document_id, classroom_id=class_id).first()
    if doc is None:
        raise Http404("课件不存在或无访问权限")

    with transaction.atomic():
        kps = db.KnowledgePoint.objects.filter(classroom_id=class_id)
        kp_doc_map = {kp.kp_id: _resolve_kp_doc_id(kp) for kp in kps}
        active_rows = list(
            db.Question.objects.filter(
                kp__classroom_id=class_id, status=db.QuestionStatus.ACTIVE
            )
        )
        target_ids = [
            qr.q_id for qr in active_rows if _resolve_question_doc_id(qr, kp_doc_map) == document_id
        ]
        if target_ids:
            db.Question.objects.filter(pk__in=target_ids).update(
                status=db.QuestionStatus.REJECTED,
                updated_at=timezone.now(),
            )
            db.VariantAssignment.objects.filter(
                question_id__in=target_ids, consumed=False
            ).update(revoked=True)
            db.QuestionReview.objects.bulk_create(
                [
                    db.QuestionReview(
                        question_id=qid,
                        reviewer_id=account.user_id,
                        decision="rejected",
                        note=f"批量停用课件：{doc.original_name}",
                    )
                    for qid in target_ids
                ]
            )
    if target_ids:
        messages.success(
            request,
            f"已停用课件「{doc.original_name}」下的 {len(target_ids)} 道已开放题目（历史作答已保留）。",
        )
    else:
        messages.info(request, f"课件「{doc.original_name}」下当前没有需要停用的已开放题目。")
    return redirect("teacher_courseware", class_id=class_id)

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
    ctx["publication_disabled"] = db.Document.objects.filter(
        pk=ctx["job"].document_id, classroom_id=class_id, publication_enabled=False
    ).exists()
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
    idx = _build_doc_question_index(class_id)
    review_rows = (
        db.QuestionReview.objects.filter(question__kp__classroom_id=class_id)
        .order_by("created_at", "id")
        .values_list("question_id", "decision", "note")
    )
    approved_ids: set[str] = set()
    review_notes: dict[str, str] = {}
    all_questions = ctx["questions"]
    active_ids = {q.q_id for q in all_questions if q.status == "active"}
    for q_id, decision, note in review_rows:
        if decision == "approved" and q_id in active_ids:
            approved_ids.add(q_id)
        if note:
            review_notes[q_id] = note

    for q in all_questions:
        _attach_question_meta(
            q,
            q_doc_id=idx["q_doc_map"].get(q.q_id, ""),
            doc_map=idx["doc_map"],
            kp_title_map=idx["kp_title_map"],
            latest_note=review_notes.get(q.q_id, ""),
        )

    summary = {
        "all": len(all_questions),
        "active": sum(1 for q in all_questions if q.status == "active"),
        "approved": sum(1 for q in all_questions if q.status == "active" and q.q_id in approved_ids),
        "unreviewed": sum(1 for q in all_questions if q.status == "active" and q.q_id not in approved_ids),
        "needs_review": sum(1 for q in all_questions if q.status == "needs_review"),
        "rejected": sum(1 for q in all_questions if q.status == "rejected"),
        "variant": sum(1 for q in all_questions if q.variant_of),
    }

    filter_doc = request.GET.get("doc", "").strip()
    filter_kp = request.GET.get("kp", "").strip()
    filter_status = request.GET.get("status", "all").strip() or "all"
    filter_kind = request.GET.get("kind", "all").strip() or "all"
    filter_query = request.GET.get("q", "").strip()

    filtered = list(all_questions)
    if filter_doc:
        filtered = [q for q in filtered if getattr(q, "doc_id", "") == filter_doc]
    if filter_kp:
        filtered = [q for q in filtered if q.kp_id == filter_kp]
    if filter_status == "active":
        filtered = [q for q in filtered if q.status == "active"]
    elif filter_status == "approved":
        filtered = [q for q in filtered if q.status == "active" and q.q_id in approved_ids]
    elif filter_status == "unreviewed":
        filtered = [q for q in filtered if q.status == "active" and q.q_id not in approved_ids]
    elif filter_status in ("needs_review", "rejected"):
        filtered = [q for q in filtered if q.status == filter_status]
    if filter_kind == "base":
        filtered = [q for q in filtered if not q.variant_of]
    elif filter_kind == "variant":
        filtered = [q for q in filtered if bool(q.variant_of)]
    if filter_query:
        kw = filter_query.lower()
        filtered = [
            q for q in filtered
            if kw in q.stem.lower()
            or kw in getattr(q, "kp_title", "").lower()
            or kw in q.q_id.lower()
            or kw in getattr(q, "doc_name", "").lower()
        ]

    view_mode = request.GET.get("view", "cards").strip()
    if view_mode not in ("cards", "table"):
        view_mode = "cards"

    paginator = Paginator(filtered, 20)
    page_obj = paginator.get_page(request.GET.get("page", "1"))
    page_questions = list(page_obj.object_list)

    batch_approve_ids = [
        q.q_id for q in filtered if q.status == "active" and q.q_id not in approved_ids
    ]
    page_batch_approve_ids = [
        q.q_id for q in page_questions if q.status == "active" and q.q_id not in approved_ids
    ]

    keep_params = {}
    for k, v in (
        ("doc", filter_doc),
        ("kp", filter_kp),
        ("status", filter_status if filter_status != "all" else ""),
        ("kind", filter_kind if filter_kind != "all" else ""),
        ("q", filter_query),
        ("view", view_mode if view_mode != "cards" else ""),
    ):
        if v:
            keep_params[k] = v

    view_params = {k: v for k, v in keep_params.items() if k != "view"}

    ctx.update({
        "questions": page_questions,
        "page_obj": page_obj,
        "paginator": paginator,
        "total_filtered": len(filtered),
        "view_mode": view_mode,
        "approved_ids": approved_ids,
        "review_notes": review_notes,
        "summary": summary,
        "docs": idx["docs"],
        "kps": idx["kps"],
        "filter_doc": filter_doc,
        "filter_kp": filter_kp,
        "filter_status": filter_status,
        "filter_kind": filter_kind,
        "filter_query": filter_query,
        "batch_approve_ids": batch_approve_ids,
        "page_batch_approve_ids": page_batch_approve_ids,
        "current_query": urlencode(keep_params),
        "base_query": urlencode(keep_params),
        "view_query": urlencode(view_params),
        "has_active_filters": bool(view_params),
    })
    return render(request, "teacher/questions.html", ctx)


@teacher_required
@require_POST
def batch_approve_questions(request, class_id: str):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    raw_ids = [qid.strip() for qid in request.POST.getlist("q_ids") if qid.strip()]
    note = request.POST.get("note", "").strip()[:1000] or "批量抽检合格"
    target_ids: list[str] = []
    if raw_ids:
        with transaction.atomic():
            # 严守红线：仅允许批量通过 status='active' 的已开放题，绝不放行待复核或已退回题
            target_ids = list(
                db.Question.objects.filter(
                    pk__in=raw_ids,
                    kp__classroom_id=class_id,
                    status=db.QuestionStatus.ACTIVE,
                ).values_list("q_id", flat=True)
            )
            if target_ids:
                db.QuestionReview.objects.bulk_create(
                    [
                        db.QuestionReview(
                            question_id=qid,
                            reviewer_id=account.user_id,
                            decision="approved",
                            note=note,
                        )
                        for qid in target_ids
                    ]
                )
    if target_ids:
        messages.success(request, f"已批量标记 {len(target_ids)} 道已开放题目为抽检合格。")
    else:
        messages.info(request, "没有可批量通过的已开放题目（待复核与已退回题目已自动忽略）。")

    return_query = request.POST.get("return_query", "").strip()
    base_url = reverse("teacher_questions", args=[class_id])
    if return_query:
        parsed = parse_qs(return_query, keep_blank_values=False)
        safe_params = {
            k: parsed[k][0]
            for k in ("doc", "kp", "status", "kind", "q", "view")
            if k in parsed and parsed[k]
        }
        if safe_params:
            return redirect(f"{base_url}?{urlencode(safe_params)}")
    return redirect(base_url)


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
    q_row = db.Question.objects.select_related("kp").filter(pk=q_id, kp__classroom_id=class_id).first()
    if q_row is not None:
        kp_doc_id = _resolve_kp_doc_id(q_row.kp)
        doc_id = _resolve_question_doc_id(q_row, {q_row.kp_id: kp_doc_id})
        doc = db.Document.objects.filter(pk=doc_id, classroom_id=class_id).first() if doc_id else None
        _attach_question_meta(
            ctx["q"],
            q_doc_id=doc_id,
            doc_map={doc_id: doc} if doc else {},
            kp_title_map={q_row.kp_id: q_row.kp.title},
            latest_note=note,
        )
    else:
        object.__setattr__(ctx["q"], "latest_note", note)
    ctx["saved_note"] = note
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
    path("classes/new/", create_class, name="teacher_create_class"),
    path("classes/<str:class_id>/manage/", manage_class, name="teacher_manage_class"),
    path("register/", register, {"role": db.Role.STUDENT}, name="teacher_register"),
    path("register/teacher/", register, {"role": db.Role.TEACHER}, name="teacher_register_teacher"),
    path("", dashboard, name="teacher_dashboard"),
    path(
        "classes/<str:class_id>/courseware/",
        courseware,
        name="teacher_courseware",
    ),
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
    path("classes/<str:class_id>/documents/<str:document_id>/publication/",
         publication, name="teacher_publication"),
    path(
        "classes/<str:class_id>/documents/<str:document_id>/deactivate/",
        deactivate_document,
        name="teacher_deactivate_document",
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
        "classes/<str:class_id>/questions/batch-approve/",
        batch_approve_questions,
        name="teacher_batch_approve_questions",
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
