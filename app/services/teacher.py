"""教师端服务层：无框架控制器、建库进度计算与控制器装配。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from django.conf import settings

from app.auth.permissions import auth_service
from app.core.interfaces import AuthService, ReviewAndReportService
from app.core.schemas import BuildJob, ClassReport, UserAccount
from app.modules.resolver import review_service
from app.repositories.teacher import (
    DjangoTeacherRepository,
    StoredDocument,
    TeacherRepository,
)
from app.services.upload import save_private_upload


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

    extracting_prog = diagnostics.get("extracting_progress")
    if (
        effective_stage == "extracting"
        and isinstance(extracting_prog, dict)
        and int(extracting_prog.get("total") or 0) > 0
    ):
        done = max(0, int(extracting_prog.get("done") or 0))
        total = max(1, int(extracting_prog.get("total") or 1))
        done = min(done, total)
        percent = 25 + round(27 * done / total)
        if job.status == "running":
            stage_label = f"正在抽取知识点（{done}/{total} 个片段）"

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



def _get_controller() -> TeacherController:
    upload_root = Path(getattr(settings, "COURSEWARE_ROOT", Path("data/courseware")))
    return TeacherController(
        auth=auth_service,
        repo=DjangoTeacherRepository(),
        report_service=review_service,
        upload_root=upload_root,
    )
