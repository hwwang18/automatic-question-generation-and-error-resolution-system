"""教师端数据访问层：仓储接口、Django ORM 适配器与查询辅助函数。

视图层与控制器通过本模块读取/写入教师端数据；本模块不依赖上传服务或 HTTP 层。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Protocol

from django.db import transaction
from django.db.models import F, Max
from django.utils import timezone

from app.core.ids import new_id
from app.core.schemas import (
    BuildJob,
    Classroom,
    DocumentType,
    Question,
)
from app.db import models as db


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


def approved_question_ids(question_ids) -> set[str]:
    ids = list(question_ids)
    if not ids:
        return set()
    return set(
        db.QuestionReview.objects.filter(
            question_id__in=ids, decision="approved"
        ).values_list("question_id", flat=True)
    )


def latest_jobs_by_document(class_id: str, document_ids) -> dict[str, db.BuildJob]:
    ids = list(document_ids)
    jobs_by_doc: dict[str, db.BuildJob] = {}
    if ids:
        for jr in (
            db.BuildJob.objects.select_related("document")
            .filter(classroom_id=class_id, document_id__in=ids)
            .order_by("-created_at")
        ):
            jobs_by_doc.setdefault(jr.document_id, jr)
    return jobs_by_doc


def question_review_rows(class_id: str):
    return list(
        db.QuestionReview.objects.filter(question__kp__classroom_id=class_id)
        .order_by("created_at", "id")
        .values_list("question_id", "decision", "note")
    )


def question_meta_for(class_id: str, q_id: str) -> Optional[dict]:
    q_row = (
        db.Question.objects.select_related("kp")
        .filter(pk=q_id, kp__classroom_id=class_id)
        .first()
    )
    if q_row is None:
        return None
    kp_doc_id = _resolve_kp_doc_id(q_row.kp)
    doc_id = _resolve_question_doc_id(q_row, {q_row.kp_id: kp_doc_id})
    doc = (
        db.Document.objects.filter(pk=doc_id, classroom_id=class_id).first()
        if doc_id
        else None
    )
    return {
        "q_doc_id": doc_id,
        "doc_map": {doc_id: doc} if doc else {},
        "kp_title_map": {q_row.kp_id: q_row.kp.title},
    }


def is_publication_disabled(class_id: str, document_id: str) -> bool:
    return db.Document.objects.filter(
        pk=document_id, classroom_id=class_id, publication_enabled=False
    ).exists()


def batch_approve_active_questions(
    class_id: str, raw_ids: list[str], *, reviewer_id: str, note: str
) -> list[str]:
    target_ids: list[str] = []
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
                        reviewer_id=reviewer_id,
                        decision="approved",
                        note=note,
                    )
                    for qid in target_ids
                ]
            )
    return target_ids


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
                from app.services.publication import invalidate_questions
                invalidate_questions([row.pk])
            db.QuestionReview.objects.create(question=row, reviewer_id=reviewer_id,
                decision=decision, note=note[:1000])
            return row.to_schema()
