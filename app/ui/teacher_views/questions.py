"""教师端题库抽检、批量通过与单题审核视图。"""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, teacher_required
from app.repositories.teacher import (
    _build_doc_question_index,
    batch_approve_active_questions,
    question_meta_for,
    question_review_rows,
)
from app.services.teacher import _get_controller
from app.ui.teacher_views.common import _attach_question_meta, is_htmx_request


@teacher_required
@require_GET
def questions(request, class_id: str):
    account = current_account(request)
    ctx = _get_controller().get_questions_context(account, class_id)
    idx = _build_doc_question_index(class_id)
    review_rows = question_review_rows(class_id)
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
        target_ids = batch_approve_active_questions(
            class_id, raw_ids, reviewer_id=account.user_id, note=note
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
    meta = question_meta_for(class_id, q_id)
    if meta is not None:
        _attach_question_meta(
            ctx["q"],
            q_doc_id=meta["q_doc_id"],
            doc_map=meta["doc_map"],
            kp_title_map=meta["kp_title_map"],
            latest_note=note,
        )
    else:
        object.__setattr__(ctx["q"], "latest_note", note)
    ctx["saved_note"] = note
    if is_htmx_request(dict(request.headers)):
        return render(request, template, ctx)
    return redirect("teacher_questions", class_id=class_id)
