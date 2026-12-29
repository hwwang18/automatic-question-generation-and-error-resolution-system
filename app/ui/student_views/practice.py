"""学生端练习、题目页与题单局部刷新视图。"""

from __future__ import annotations

import uuid

from urllib.parse import urlencode

from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from app.auth.permissions import auth_service, current_account, student_required
from app.core.schemas import PolicyConfig, StudentQuestionView
from app.queries import student as student_queries
from app.services.publication import version


@student_required
@require_GET
def rail_partial(request, class_id):
    """HTMX 局部刷新右侧答题卡（作答后由服务端重建，移除已消费的变式入口）。"""
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    current_q_id = request.GET.get("current") or None
    rail = student_queries.build_student_question_rail(
        account.user_id, class_id, current_q_id=current_q_id,
        doc_filter=request.GET.get("doc", "").strip(), page=request.GET.get("page", 1)
    )
    return render(request, "student/partials/question_rail.html", {
        "classroom": classroom,
        "rail": rail,
        "active_doc_filter": rail["doc_filter"],
    })


@student_required
@require_GET
def practice(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    if student_queries.student_session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    doc_filter = request.GET.get("doc", "").strip()
    question, has_questions = student_queries.find_next_student_question(
        account.user_id, class_id, doc_filter
    )
    if question is None:
        rail = student_queries.build_student_question_rail(
            account.user_id, class_id, doc_filter=doc_filter,
            page=request.GET.get("page", 1),
        )
        return render(request, "student/practice.html", {
            "classroom": classroom,
            "active_doc_filter": rail["doc_filter"],
            "completed": has_questions,
            "rail": rail,
            "done": student_queries.student_session_count(account.user_id, class_id),
            "limit": PolicyConfig().session_max_questions,
        })
    url = reverse("student_question", args=[class_id, question.pk])
    return redirect(url + ("?" + urlencode({"doc": doc_filter}) if doc_filter else ""))


@student_required
@require_GET
def question(request, class_id, q_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    full = auth_service.assert_student_question_access(account, class_id, q_id)
    publication_version = version(full.evidence.document_id)
    if publication_version is None:
        raise Http404("课件已停用")
    if not full.evidence.is_student_ready:
        raise Http404("题目出处尚未核实")
    assignment_id = None
    if full.variant_of:
        assignment = student_queries.find_variant_assignment(account.user_id, class_id, q_id)
        if assignment is None:
            raise Http404("变式不存在或无权访问")
        assignment_id = assignment.pk
    if student_queries.student_session_count(account.user_id, class_id) >= PolicyConfig().session_max_questions:
        return redirect("student_review", class_id=class_id)
    safe = StudentQuestionView.from_question(full, assignment_id)
    rail = student_queries.build_student_question_rail(
        account.user_id, class_id, current_q_id=q_id,
        doc_filter=request.GET.get("doc", "").strip(), page=request.GET.get("page", 1),
    )
    return render(request, "student/practice.html", {
        "classroom": classroom,
        "question": safe,
        "publication_version": publication_version,
        "attempt_id": uuid.uuid4().hex,
        "rail": rail,
        "active_doc_filter": rail["doc_filter"],
        "current_doc_name": next(
            (item["doc_name"] for item in rail["items"] if item["is_current"]), ""
        ),
        "done": student_queries.student_session_count(account.user_id, class_id),
        "limit": PolicyConfig().session_max_questions,
    })
