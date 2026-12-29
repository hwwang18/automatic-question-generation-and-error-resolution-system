"""全局导航上下文处理器：为左侧 Sidebar App Shell 与班级切换下拉提供数据。

安全约束：
- 仅查询当前登录用户有权访问的班级；
- URL 中的 ``class_id`` 只有属于当前用户授权班级集合时才暴露为 ``nav_active_class``；
- ``nav_sidebar_class`` 优先取 ``nav_active_class``，在工作台首页默认取用户首个授权班级，
  使侧边栏在任何页面都提供一键直达的二级功能入口。
"""

from __future__ import annotations

from django.db.models import F

from app.db import models as db
from app.services.publication import published_questions

_TEACHER_SECTIONS = {
    "teacher_manage_class": "classes",
    "teacher_create_class": "classes",
    "teacher_dashboard": "dashboard",
    "teacher_courseware": "courseware",
    "teacher_job_status": "courseware",
    "teacher_questions": "questions",
    "teacher_class_report": "report",
}

_STUDENT_SECTIONS = {
    "student_dashboard": "dashboard",
    "student_class_home": "overview",
    "student_practice": "practice",
    "student_question": "practice",
    "student_submit": "practice",
    "student_followup": "practice",
    "student_online_status": "practice",
    "student_history": "history",
    "student_wrong_book": "wrong_book",
    "student_continue_wrong": "wrong_book",
    "student_review": "review",
}


def _is_student_ready_evidence(evidence: object) -> bool:
    return isinstance(evidence, dict) and evidence.get("match") in ("exact", "normalized")


def navigation(request) -> dict:
    empty = {
        "nav_classes": [],
        "nav_active_class": None,
        "nav_active_class_id": None,
        "nav_sidebar_class": None,
        "nav_sidebar_class_id": None,
        "nav_counts": {},
        "nav_section": "",
    }
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return empty

    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else ""
    if (request.headers.get("HX-Request") == "true" and url_name in
            {"student_submit", "student_followup", "student_online_status", "student_rail"}):
        return empty

    role = getattr(user, "role", "")
    if role == "teacher":
        classes = list(db.Classroom.objects.filter(teacher_id=user.pk).order_by("class_id"))
        section_map = _TEACHER_SECTIONS
    elif role == "student":
        classes = list(
            db.Classroom.objects.filter(memberships__student_id=user.pk)
            .distinct()
            .order_by("class_id")
        )
        section_map = _STUDENT_SECTIONS
    else:
        return empty

    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else ""
    nav_section = section_map.get(url_name, "")
    raw_class_id = match.kwargs.get("class_id") if match else None

    active_class = None
    if raw_class_id:
        for cls in classes:
            if cls.class_id == raw_class_id:
                active_class = cls
                break

    preferred = request.session.get("teacher_class_id") if role == "teacher" else None
    sidebar_class = active_class or next(
        (cls for cls in classes if cls.pk == preferred), classes[0] if classes else None
    )

    nav_counts: dict[str, int] = {}
    if sidebar_class is not None:
        cid = sidebar_class.class_id
        if role == "student" and cid in getattr(request, "_student_counts", {}):
            nav_counts = request._student_counts[cid]
        elif role == "teacher":
            nav_counts = {
                "docs": db.Document.objects.filter(classroom_id=cid).count(),
                "active_jobs": db.BuildJob.objects.filter(
                    classroom_id=cid, status__in=["queued", "running"]
                ).count(),
                "questions": db.Question.objects.filter(kp__classroom_id=cid).count(),
                "active_questions": db.Question.objects.filter(
                    kp__classroom_id=cid, status="active"
                ).count(),
                "needs_review": db.Question.objects.filter(
                    kp__classroom_id=cid, status="needs_review"
                ).count(),
            }
        elif role == "student":
            base_qs = (published_questions(cid).filter(variant_of__isnull=True,
                evidence__match__in=["exact", "normalized"])
                .exclude(attempts__student_id=user.pk))
            todo_base = base_qs.count()
            todo_variants = db.VariantAssignment.objects.filter(
                wrong__student_id=user.pk, wrong__classroom_id=cid,
                cycle_no=F("wrong__cycle_no"), consumed=False, revoked=False,
                question__status="active", question__evidence__match__in=["exact", "normalized"],
            ).exclude(question__evidence__document_id__in=db.Document.objects.filter(
                classroom_id=cid, publication_enabled=False).values_list("pk", flat=True)).count()
            nav_counts = {
                "todo": todo_base + todo_variants,
                "history": db.Attempt.objects.filter(
                    student_id=user.pk, classroom_id=cid
                ).count(),
                "wrong_open": db.WrongItem.objects.filter(
                    student_id=user.pk, classroom_id=cid
                )
                .exclude(state="RESOLVED")
                .count(),
            }

    return {
        "nav_classes": classes,
        "nav_active_class": active_class,
        "nav_active_class_id": active_class.class_id if active_class else None,
        "nav_sidebar_class": sidebar_class,
        "nav_sidebar_class_id": sidebar_class.class_id if sidebar_class else None,
        "nav_counts": nav_counts,
        "nav_section": nav_section,
    }
