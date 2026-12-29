"""学生端总览、班级首页与班级邀请处理视图。"""

from __future__ import annotations

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import auth_service, current_account, student_required
from app.core.schemas import PolicyConfig
from app.queries import student as student_queries
from app.services.management import accept_invitation, decline_invitation


@student_required
@require_GET
def dashboard(request):
    account = current_account(request)
    classes, cards, primary_rail = student_queries.student_dashboard_cards(account.user_id)
    request._student_counts = {
        card["classroom"].pk: {"todo": card["todo_count"], "history": card["history_count"],
                              "wrong_open": card["wrong_open_count"]} for card in cards
    }
    primary_card = cards[0] if cards else None
    courseware_groups = (
        student_queries.build_courseware_practice_groups(primary_card["classroom"].pk, primary_rail)
        if primary_card and primary_rail
        else []
    )
    recent_wrong = []
    done = 0
    limit = PolicyConfig().session_max_questions
    resolved_count = 0
    if primary_card is not None:
        cid = primary_card["classroom"].pk
        done = student_queries.student_session_count(account.user_id, cid)
        resolved_count = primary_card["resolved_count"]
        recent_wrong = student_queries.recent_wrong_items(account.user_id, cid, 4)
    return render(request, "student/dashboard.html", {
        "classes": classes,
        "class_cards": cards,
        "primary_card": primary_card,
        "primary_rail": primary_rail,
        "courseware_groups": courseware_groups,
        "recent_wrong": recent_wrong,
        "done": done,
        "limit": limit,
        "resolved_count": resolved_count,
        "pending_invitations": student_queries.pending_invitations(account.user_id),
    })


@student_required
@require_GET
def class_home(request, class_id):
    account = current_account(request)
    classroom = auth_service.get_authorized_class(account, class_id)
    rail = student_queries.build_student_question_rail(
        account.user_id, class_id, include_items=False
    )
    done = student_queries.student_session_count(account.user_id, class_id)
    limit = PolicyConfig().session_max_questions
    summary = student_queries.student_class_home_summary(account.user_id, class_id)
    wrong_open = summary["wrong_open"]
    resolved_count = summary["resolved_count"]
    history_count = summary["history_count"]
    request._student_counts = {class_id: {"todo": rail["todo_count"], "history": history_count,
                                         "wrong_open": wrong_open}}
    courseware_groups = student_queries.build_courseware_practice_groups(class_id, rail)
    return render(request, "student/class_home.html", {
        "classroom": classroom,
        "rail": rail,
        "courseware_groups": courseware_groups,
        "recent_wrong": summary["recent_wrong"],
        "done": done,
        "limit": limit,
        "wrong_open": wrong_open,
        "resolved_count": resolved_count,
        "history_count": history_count,
    })


@student_required
@require_POST
def accept_class_invitation(request, invitation_id):
    invitation = accept_invitation(actor=request.user, invitation_id=invitation_id)
    if invitation is None:
        raise Http404("邀请不存在或已处理")
    messages.success(request, f"已加入「{invitation.classroom.name}」。")
    return redirect("student_dashboard")


@student_required
@require_POST
def decline_class_invitation(request, invitation_id):
    invitation = decline_invitation(actor=request.user, invitation_id=invitation_id)
    if invitation is None:
        raise Http404("邀请不存在或已处理")
    messages.info(request, f"已拒绝加入「{invitation.classroom.name}」。")
    return redirect("student_dashboard")
