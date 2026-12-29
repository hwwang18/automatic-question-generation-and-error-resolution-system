"""学生端错题本与继续练习入口视图。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from app.auth.permissions import auth_service, current_account, student_required
from app.core.orchestrator import CONTINUE_INTENT
from app.queries import student as student_queries
from app.services.publication import version


@student_required
@require_GET
def wrong_book(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    filter_state = request.GET.get("state", "all").strip() or "all"
    data = student_queries.build_wrong_book_data(account.user_id, class_id, filter_state)
    return render(request, "student/wrong_book.html", {
        "classroom": classroom,
        "items": data["rows"],
        "summary": data["summary"],
        "filter_state": filter_state,
    })


@student_required
@require_GET
def continue_wrong(request, class_id, wrong_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    item = student_queries.get_student_wrong_item(account.user_id, class_id, wrong_id)
    if item is None:
        raise Http404("错题不存在或无权访问")
    if version(student_queries.resolve_doc_id(item.kp)) is None:
        return HttpResponse("课件已停用，历史作答仍可查看。", status=409)
    from_plan = request.GET.get("intent") == "plan"
    if from_plan:
        return redirect("student_review", class_id=class_id)
    available = student_queries.first_open_assignment(item)
    if available:
        return redirect("student_question", class_id=class_id, q_id=available.question_id)
    source = student_queries.latest_wrong_source(item)
    if source is None:
        return HttpResponse("来源题已退回或不可用，历史作答仍可查看。", status=409)
    response = redirect("student_followup", class_id=class_id,
                        attempt_id=source.attempt_id)
    if item.state == "RESOLVED":
        response["Location"] += "?revisit=1"
    else:
        intent = CONTINUE_INTENT[item.state]
        response["Location"] += "?" + urlencode({"intent": intent})
    return response
