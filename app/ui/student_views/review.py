"""学生端复盘、重规划与复习任务启动视图。"""

from __future__ import annotations

from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, student_required
from app.core.schemas import PolicyConfig
from app.modules.resolver import ReviewConflict, review_service
from app.queries import student as student_queries
from app.services.review_plan import replan_review_plan


@student_required
@require_GET
def review(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    data = student_queries.build_review_data(account.user_id, class_id)
    return render(request, "student/review.html", {
        "classroom": classroom, "report": data["report"], "plan": data["plan"],
        "done": data["done"], "limit": PolicyConfig().session_max_questions,
        "tasks": data["tasks"], "remaining": data["remaining"],
    })


@student_required
@require_POST
def generate_review(request, class_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    try:
        review_service.build_student_review(student_id=account.user_id,
            class_id=class_id)
    except ReviewConflict:
        pass  # 并发请求已经生成这批作答的报告，直接展示已提交结果。
    return redirect("student_review", class_id=class_id)


@student_required
@require_POST
def replan_review(request, class_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    replan_review_plan(account.user_id, class_id, review_service)
    return redirect("student_review", class_id=class_id)


@student_required
@require_POST
def start_review_task(request, class_id, task_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    result = student_queries.resolve_review_task_action(account.user_id, class_id, task_id)
    action = result["action"]
    if action == "missing":
        raise Http404("复习任务不存在")
    if action == "conflict":
        return HttpResponse(result["message"], status=409)
    if action == "assignment":
        return redirect("student_question", class_id=class_id, q_id=result["question_id"])
    from app.ui.student_views import submission as submission_views
    return submission_views._queue_followup(
        request, result["source"], result["intent"], result["task"]
    )
