"""教师端课件工作台、投放与上传下载视图。"""

from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import (
    FileResponse,
    Http404,
    HttpResponseBadRequest,
)
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, teacher_required
from app.repositories.teacher import (
    _build_doc_question_index,
    _job_to_schema,
    latest_jobs_by_document,
)
from app.services.publication import deactivate_document_questions, set_publication
from app.services.teacher import _build_progress_info, _get_controller
from app.services.upload import UploadValidationError
from app.ui.teacher_views.common import _human_file_size, is_htmx_request


@teacher_required
@require_GET
@never_cache
def courseware(request, class_id: str):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    idx = _build_doc_question_index(class_id)
    docs = idx["docs"]
    doc_ids = [d.document_id for d in docs]

    jobs_by_doc = latest_jobs_by_document(class_id, doc_ids)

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
    doc_name, target_ids = deactivate_document_questions(
        class_id, document_id, reviewer_id=account.user_id
    )
    if target_ids:
        messages.success(
            request,
            f"已停用课件「{doc_name}」下的 {len(target_ids)} 道已开放题目（历史作答已保留）。",
        )
    else:
        messages.info(request, f"课件「{doc_name}」下当前没有需要停用的已开放题目。")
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
