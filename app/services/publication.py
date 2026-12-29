"""课件投放开关独立于单题审核。版本隔离停用前的页面和在途请求。"""

from django.db import transaction
from django.db.models import F
from django.http import Http404
from django.utils import timezone

from app.db import models as db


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
    db.BuildJob.objects.filter(document_id=document_id, status__in=["queued", "running"]).update(
        status="interrupted", progress_stage="interrupted", run_token="",
        error_message="课件已停用，重新启用后可手动重试。", updated_at=timezone.now(),
    )
