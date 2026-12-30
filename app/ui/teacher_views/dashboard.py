"""教师端工作台视图。"""

from __future__ import annotations

from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from app.auth.permissions import current_account, teacher_required
from app.repositories.teacher import (
    _build_doc_question_index,
    _job_to_schema,
    approved_question_ids,
    latest_jobs_by_document,
)
from app.services.teacher import _build_progress_info, _get_controller
from app.ui.teacher_views.common import _human_file_size, is_htmx_request


@teacher_required
@require_GET
@never_cache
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
        approved_ids = approved_question_ids(all_q_ids)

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

        jobs_by_doc = latest_jobs_by_document(
            cid, [d.document_id for d in idx["docs"]]
        )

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
    ctx["has_active_jobs"] = any(
        r["job"] and r["job"].status in ("queued", "running")
        for r in ctx["recent_docs"]
    )
    totals["students"] = len(student_ids)
    ctx["totals"] = totals
    if is_htmx_request(dict(request.headers)) and request.GET.get("partial") == "1":
        return render(request, "teacher/partials/dashboard_pipeline.html", ctx)
    return render(request, "teacher/dashboard.html", ctx)
