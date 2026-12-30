"""课件投放开关独立于单题审核。版本隔离停用前的页面和在途请求。"""

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import Http404
from django.utils import timezone

from app.db import models as db
from app.repositories.teacher import _resolve_kp_doc_id, _resolve_question_doc_id


def disabled_ids(class_id):
    return db.Document.objects.filter(
        classroom_id=class_id, publication_enabled=False
    ).values_list("pk", flat=True)


def published_questions(class_id):
    return db.Question.objects.filter(
        kp__classroom_id=class_id, status="active"
    ).exclude(evidence__document_id__in=disabled_ids(class_id))


def version(document_id, *, lock=False):
    docs = db.Document.objects
    if lock:
        docs = docs.select_for_update()
    state = docs.filter(pk=document_id).values_list(
        "publication_enabled", "publication_version"
    ).first()
    # 兼容没有 Document 行的旧题；停用返回 None，与初始版本 0 区分。
    if state is None:
        return 0
    return state[1] if state[0] else None


@transaction.atomic
def set_publication(class_id, document_id, enabled):
    docs = db.Document.objects.filter(pk=document_id, classroom_id=class_id)
    changed = docs.filter(publication_enabled=not enabled).update(
        publication_enabled=enabled, publication_version=F("publication_version") + 1
    )
    if not changed:
        if not docs.exists():
            raise Http404("课件不存在或无访问权限")
        return
    if enabled:
        return
    # Invalidate online leases in the same transaction as the publication revision.
    jobs = db.OnlineJob.objects.filter(document_id=document_id, attempt__classroom_id=class_id,
                                       status__in=["queued", "running"])
    db.WrongItem.objects.filter(classroom_id=class_id, generation_token__in=jobs.exclude(
        token="").values("token")).update(generation_token="", generation_until=None)
    jobs.update(status="cancelled", message="课件已停用，旧结果未投放。", token="", lease_until=None)
    db.ReviewTask.objects.filter(plan__classroom_id=class_id,
        document_id=document_id, status="pending").update(status="invalid")
    db.VariantAssignment.objects.filter(
        wrong__classroom_id=class_id, question__evidence__document_id=document_id,
        consumed=False, revoked=False,
    ).update(revoked=True)
    # 同一事务作废执行令牌。即使立即重新启用，旧任务也无法通过条件写。
    # 先把受影响 job 的 running 执行快照标为 cancelled，再更新 BuildJob，避免更新后查不到。
    now = timezone.now()
    db.BuildExecution.objects.filter(
        job__document_id=document_id,
        job__status__in=["queued", "running"],
        status=db.BuildExecutionStatus.RUNNING,
    ).update(
        status=db.BuildExecutionStatus.CANCELLED,
        finished_at=now,
        failure_stage="cancelled",
        failure_message="课件已停用，旧执行未完成。",
        updated_at=now,
    )
    db.BuildJob.objects.filter(document_id=document_id, status__in=["queued", "running"]).update(
        status="interrupted", progress_stage="interrupted", run_token="",
        error_message="课件已停用，重新启用后可手动重试。", updated_at=now,
    )


def invalidate_questions(ids):
    """Called inside the review transaction, after the status change."""
    jobs = db.OnlineJob.objects.filter(status__in=("queued", "running"))
    sources = db.WrongItemSource.objects.filter(wrong_id=OuterRef("wrong_id"),
                                               cycle_no=OuterRef("cycle_no"))
    tasks = db.ReviewTask.objects.filter(status="pending").filter(
        Q(assignment__question_id__in=ids) | Exists(sources.filter(attempt__question_id__in=ids,
            attempt__question__evidence__document_id=OuterRef("document_id"))))
    # One lease per wrong/cycle: fence all work sharing the invalidated
    # synchronous token, including jobs based on another source in this cycle.
    related = jobs.filter(Q(attempt__question_id__in=ids) | Q(review_task__in=tasks)
                          | Exists(sources.filter(attempt__question_id__in=ids)))
    db.WrongItem.objects.filter(generation_token__in=related.exclude(token="").values("token")).update(
        generation_token="", generation_until=None)
    related.update(status="cancelled", message="题目已退回，请返回错题本。", token="", lease_until=None)
    db.VariantAssignment.objects.filter(consumed=False).filter(
        Q(question_id__in=ids) | Q(question__variant_of_id__in=ids)
        | Q(pk__in=tasks.values("assignment_id"))).update(revoked=True)
    tasks.update(status="invalid")
    current = db.WrongItemSource.objects.filter(wrong_id=OuterRef("pk"), cycle_no=OuterRef("cycle_no"))
    # Fence synchronous work too. A fresh request may use the historical attempt
    # to generate a different, independently validated variant.
    db.WrongItem.objects.filter(Exists(current.filter(attempt__question_id__in=ids))).update(
        generation_token="", generation_until=None)


@transaction.atomic
def deactivate_document_questions(class_id, document_id, *, reviewer_id):
    """停用课件并批量退回其下已开放题目，返回 (课件名, 被退回题目 ID 列表)。"""
    doc = db.Document.objects.filter(pk=document_id, classroom_id=class_id).first()
    if doc is None:
        raise Http404("课件不存在或无访问权限")
    kps = db.KnowledgePoint.objects.filter(classroom_id=class_id)
    kp_doc_map = {kp.kp_id: _resolve_kp_doc_id(kp) for kp in kps}
    active_rows = list(
        db.Question.objects.filter(
            kp__classroom_id=class_id, status=db.QuestionStatus.ACTIVE
        )
    )
    target_ids = [
        qr.q_id
        for qr in active_rows
        if _resolve_question_doc_id(qr, kp_doc_map) == document_id
    ]
    if target_ids:
        db.Question.objects.filter(pk__in=target_ids).update(
            status=db.QuestionStatus.REJECTED,
            updated_at=timezone.now(),
        )
        invalidate_questions(target_ids)
        db.QuestionReview.objects.bulk_create(
            [
                db.QuestionReview(
                    question_id=qid,
                    reviewer_id=reviewer_id,
                    decision="rejected",
                    note=f"批量停用课件：{doc.original_name}",
                )
                for qid in target_ids
            ]
        )
    return doc.original_name, target_ids
