"""学生端已做题目记录视图。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.shortcuts import render
from django.views.decorators.http import require_GET

from app.auth.permissions import auth_service, current_account, student_required
from app.queries.student import build_history_data


@student_required
@require_GET
def history(request, class_id):
    """已做题目记录页：仅展示当前学生本人已提交的作答（含正确答案、解析与课件引文）。"""
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    filter_result = request.GET.get("result", "all").strip() or "all"
    filter_doc = request.GET.get("doc", "").strip()
    filter_kp = request.GET.get("kp", "").strip()
    data = build_history_data(
        account.user_id, class_id,
        filter_result=filter_result, filter_doc=filter_doc, filter_kp=filter_kp,
        page=request.GET.get("page", "1"),
        attempt_id=request.GET.get("attempt", "").strip(),
    )
    keep_params = {}
    for key, value in (
        ("result", filter_result if filter_result != "all" else ""),
        ("doc", filter_doc),
        ("kp", filter_kp),
    ):
        if value:
            keep_params[key] = value
    return render(request, "student/history.html", {
        "classroom": classroom,
        "records": data["records"],
        "page_obj": data["page_obj"],
        "paginator": data["paginator"],
        "total_filtered": data["total_filtered"],
        "base_query": urlencode(keep_params),
        "summary": data["summary"],
        "docs": data["docs"],
        "kps": data["kps"],
        "filter_result": filter_result,
        "filter_doc": filter_doc,
        "filter_kp": filter_kp,
        "has_active_filters": bool(keep_params),
    })
