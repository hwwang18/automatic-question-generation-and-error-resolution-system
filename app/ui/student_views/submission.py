"""学生端作答提交、讲解跟进与在线任务视图。"""

from __future__ import annotations

from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from app.auth.permissions import auth_service, current_account, student_required
from app.core.fsm import InvalidTransition
from app.core.schemas import StudentQuestionView
from app.queries import student as student_queries
from app.services.publication import version
from app.services.review_plan import HISTORICAL_STATUSES


def _submission_orchestrator():
    from app.ui import student as student_module
    return student_module.submission_orchestrator


@student_required
@require_POST
def submit(request, class_id, q_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    selected = request.POST.get("selected_option", "")
    attempt_id = request.POST.get("attempt_id", "")
    assignment_id = request.POST.get("variant_assignment_id") or None
    try:
        publication_version = int(request.POST.get("publication_version", "0"))
    except ValueError:
        return HttpResponseBadRequest("投放版本无效")
    try:
        latency = float(request.POST.get("latency_s", "0"))
    except ValueError:
        return HttpResponseBadRequest("作答时间无效")
    if selected not in {"A", "B", "C", "D"} or not attempt_id:
        return HttpResponseBadRequest("请选择一个选项并提交作答标识")
    try:
        response = _submission_orchestrator().handle_submission(
            attempt_id=attempt_id, student_id=account.user_id,
            class_id=class_id, q_id=q_id, selected_option=selected,
            latency_s=latency, variant_assignment_id=assignment_id,
            publication_version=publication_version)
    except (InvalidTransition, ValueError) as exc:
        return HttpResponse(str(exc), status=409)
    context = {"result": response, "class_id": class_id,
               "attempt_id": attempt_id, "active_doc_filter": request.POST.get("doc", "")}
    template = ("student/partials/grade.html" if request.headers.get("HX-Request") == "true"
                else "student/result.html")
    return render(request, template, context)


@student_required
@require_http_methods(["GET", "POST"])
def followup(request, class_id, attempt_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    attempt = student_queries.get_student_attempt(account.user_id, class_id, attempt_id)
    if attempt is None:
        raise Http404("作答不存在或无权访问")
    if attempt.question.status not in HISTORICAL_STATUSES:
        return HttpResponse("题目已退回，历史作答仍可查看。", status=409)
    if version(attempt.question.evidence.get("document_id")) is None:
        return HttpResponse("课件已停用，历史作答仍可查看。")
    if request.method == "GET":
        return render(request, "student/followup_start.html",
                      {"class_id": class_id, "attempt_id": attempt_id,
                       "intent": request.GET.get("intent", "auto"),
                       "revisit": request.GET.get("revisit") == "1"})
    intent = "revisit" if request.POST.get("revisit") == "1" else request.POST.get("intent", "auto")
    return _queue_followup(request, attempt, intent)


def _queue_followup(request, attempt, intent, task=None):
    from app.worker.online import enqueue, QueueFull

    try:
        job = enqueue(attempt, intent, task)
    except QueueFull:
        return HttpResponse("待处理讲解已达上限，判分已保存，请稍后重试。", status=429)
    if job is None:
        if task is not None:
            return HttpResponse("任务已变化，请返回复习计划。", status=409)
        return HttpResponse("当前无需生成讲解，作答记录已保存。")
    return _job_response(request, job)


@student_required
@require_GET
def online_status(request, class_id, job_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    job = student_queries.get_student_online_job(account.user_id, class_id, job_id)
    if not job:
        raise Http404("任务不存在或无权访问")
    return _job_response(request, job)


def _job_response(request, job):
    from app.worker.online import ACTIVE, EXPIRED

    row = job.attempt
    cid = row.classroom_id
    partial = request.headers.get("HX-Request") == "true"
    if job.status in ACTIVE:
        if job.deadline <= timezone.now():
            return HttpResponse(EXPIRED)
        url = reverse("student_online_status", args=[cid, job.pk])
        template = "student/partials/online_wait.html" if partial else "student/online_wait.html"
        response = render(request, template, {"status_url": url, "class_id": cid}, status=202)
        response["Location"] = url
        response["Retry-After"] = "2"
        response["Cache-Control"] = "no-store"
        return response
    if job.status == "cancelled" or version(job.document_id) != job.publication_version:
        return HttpResponse(job.message or "课件状态已变化，未投放。")
    result = _submission_orchestrator()._response(row)
    if job.assignment_id and job.wrong.cycle_no == job.cycle_no:
        assignment = student_queries.find_open_assignment(job.wrong, job.assignment_id)
        if assignment:
            if job.review_task_id:
                return redirect("student_question", class_id=cid, q_id=assignment.question_id)
            result.next_variant = StudentQuestionView.from_question(assignment.question.to_schema(), assignment.pk)
    template = "student/partials/followup.html" if partial else "student/followup.html"
    response = render(request, template, {"result": result, "class_id": cid})
    if partial:
        response["HX-Trigger"] = "rail-refresh"
    response["Cache-Control"] = "no-store"
    return response
