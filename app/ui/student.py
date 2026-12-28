"""学生端：练习、即时反馈、错题本和复盘。"""

from __future__ import annotations

import uuid
import time

from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.db.models import F
from django.shortcuts import redirect, render
from django.urls import path
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from app.auth.permissions import auth_service, current_account, student_required
from app.core.fsm import InvalidTransition
from app.core.llm import LLMError, MockLLM, build_llm_client
from app.core.orchestrator import submission_orchestrator, open_assignments, session_count
from app.core.schemas import StudentQuestionView, PolicyConfig
from app.db import models as db
from app.modules.resolver import review_service, ReviewConflict


@student_required
@require_GET
def dashboard(request):
    account = current_account(request)
    classes = db.Classroom.objects.filter(memberships__student_id=account.user_id)
    return render(request, "student/dashboard.html", {"classes": classes})


@student_required
@require_GET
def practice(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    if session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    question = db.Question.objects.filter(kp__classroom_id=class_id,
        status="active", variant_of__isnull=True).exclude(
            attempts__student_id=account.user_id).order_by("q_id").first()
    if question is None:
        has_questions = db.Question.objects.filter(kp__classroom_id=class_id,
            status="active", variant_of__isnull=True).exists()
        return render(request, "student/practice.html",
                      {"classroom": classroom, "completed": has_questions})
    return redirect("student_question", class_id=class_id, q_id=question.pk)


@student_required
@require_GET
def question(request, class_id, q_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    full = auth_service.assert_student_question_access(account, class_id, q_id)
    if not full.evidence.is_student_ready:
        raise Http404("题目出处尚未核实")
    assignment_id = None
    if full.variant_of:
        assignment = db.VariantAssignment.objects.filter(question_id=q_id,
            wrong__student_id=account.user_id, wrong__classroom_id=class_id,
            cycle_no=F("wrong__cycle_no"), revoked=False, consumed=False).first()
        if assignment is None:
            raise Http404("变式不存在或无权访问")
        assignment_id = assignment.pk
    if session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    safe = StudentQuestionView.from_question(full, assignment_id)
    return render(request, "student/practice.html", {
        "classroom": classroom, "question": safe,
        "attempt_id": uuid.uuid4().hex,
    })


@student_required
@require_POST
def submit(request, class_id, q_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    selected = request.POST.get("selected_option", "")
    attempt_id = request.POST.get("attempt_id", "")
    assignment_id = request.POST.get("variant_assignment_id") or None
    try:
        latency = float(request.POST.get("latency_s", "0"))
    except ValueError:
        return HttpResponseBadRequest("作答时间无效")
    if selected not in {"A", "B", "C", "D"} or not attempt_id:
        return HttpResponseBadRequest("请选择一个选项并提交作答标识")
    try:
        response = submission_orchestrator.handle_submission(
            attempt_id=attempt_id, student_id=account.user_id,
            class_id=class_id, q_id=q_id, selected_option=selected,
            latency_s=latency, variant_assignment_id=assignment_id)
    except (InvalidTransition, ValueError) as exc:
        return HttpResponse(str(exc), status=409)
    context = {"result": response, "class_id": class_id,
               "attempt_id": attempt_id}
    template = ("student/partials/grade.html" if request.headers.get("HX-Request") == "true"
                else "student/result.html")
    return render(request, template, context)


@student_required
@require_http_methods(["GET", "POST"])
def followup(request, class_id, attempt_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    if not db.Attempt.objects.filter(pk=attempt_id, student_id=account.user_id,
                                     classroom_id=class_id).exists():
        raise Http404("作答不存在或无权访问")
    if request.method == "GET":
        return render(request, "student/followup_start.html",
                      {"class_id": class_id, "attempt_id": attempt_id,
             "revisit": request.GET.get("revisit") == "1"})
    response = submission_orchestrator.complete_followup(
        attempt_id=attempt_id, student_id=account.user_id, class_id=class_id,
        revisit=request.POST.get("revisit") == "1")
    template = ("student/partials/followup.html" if request.headers.get("HX-Request") == "true"
                else "student/followup.html")
    return render(request, template, {"result": response, "class_id": class_id})


@student_required
@require_GET
def wrong_book(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    rows = list(db.WrongItem.objects.filter(student_id=account.user_id,
        classroom_id=class_id).select_related("kp").order_by("-last_event_at"))
    return render(request, "student/wrong_book.html",
                  {"classroom": classroom, "items": rows})


@student_required
@require_GET
def continue_wrong(request, class_id, wrong_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    item = db.WrongItem.objects.filter(pk=wrong_id, student_id=account.user_id,
                                        classroom_id=class_id).first()
    if item is None:
        raise Http404("错题不存在或无权访问")
    available = open_assignments(item).first()
    if available:
        return redirect("student_question", class_id=class_id, q_id=available.question_id)
    source = db.WrongItemSource.objects.filter(wrong=item,
        cycle_no=item.cycle_no).order_by("-created_at", "-pk").first()
    if source is None:
        raise Http404("暂无可继续的作答")
    response = redirect("student_followup", class_id=class_id,
                        attempt_id=source.attempt_id)
    if item.state == "RESOLVED":
        response["Location"] += "?revisit=1"
    return response


@student_required
@require_GET
def review(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    report = db.ReviewReport.objects.filter(student_id=account.user_id,
        classroom_id=class_id).first()
    plan = getattr(report, "plan", None)
    if report and not plan:  # 迁移前的历史计划没有 report 外键
        plan = db.ReviewPlan.objects.filter(student_id=account.user_id,
            classroom_id=class_id, report__isnull=True).first()
    done = session_count(account.user_id, class_id)
    return render(request, "student/review.html", {
        "classroom": classroom, "report": report, "plan": plan, "done": done,
        "limit": PolicyConfig().session_max_questions,
    })


@student_required
@require_POST
def generate_review(request, class_id):
    account = current_account(request)
    auth_service.get_authorized_class(account, class_id)
    try:
        llm = build_llm_client()
    except LLMError:
        llm = MockLLM()
    if hasattr(llm, "deadline"):
        llm.deadline = time.monotonic() + 30
    try:
        review_service.build_student_review(student_id=account.user_id,
            class_id=class_id, llm=llm)
    except ReviewConflict:
        pass  # 并发请求已经生成这批作答的报告，直接展示已提交结果。
    finally:
        if hasattr(llm, "close"):
            llm.close()
    return redirect("student_review", class_id=class_id)


urlpatterns = [
    path("", dashboard, name="student_dashboard"),
    path("classes/<str:class_id>/practice/", practice, name="student_practice"),
    path("classes/<str:class_id>/questions/<str:q_id>/", question, name="student_question"),
    path("classes/<str:class_id>/questions/<str:q_id>/submit/", submit, name="student_submit"),
    path("classes/<str:class_id>/attempts/<str:attempt_id>/followup/", followup,
         name="student_followup"),
    path("classes/<str:class_id>/wrong-items/", wrong_book, name="student_wrong_book"),
    path("classes/<str:class_id>/wrong-items/<str:wrong_id>/continue/", continue_wrong,
         name="student_continue_wrong"),
    path("classes/<str:class_id>/review/", review, name="student_review"),
    path("classes/<str:class_id>/review/generate/", generate_review,
         name="student_generate_review"),
]
