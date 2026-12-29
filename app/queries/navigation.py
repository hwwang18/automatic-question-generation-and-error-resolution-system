"""全局导航查询：授权班级列表与侧边栏计数。"""

from __future__ import annotations

from django.db.models import F

from app.db import models as db
from app.services.publication import published_questions


def classes_for_user(user, role: str) -> list:
    if role == "teacher":
        return list(db.Classroom.objects.filter(teacher_id=user.pk).order_by("class_id"))
    if role == "student":
        return list(
            db.Classroom.objects.filter(memberships__student_id=user.pk)
            .distinct()
            .order_by("class_id")
        )
    return []


def teacher_nav_counts(class_id: str) -> dict[str, int]:
    return {
        "docs": db.Document.objects.filter(classroom_id=class_id).count(),
        "active_jobs": db.BuildJob.objects.filter(
            classroom_id=class_id, status__in=["queued", "running"]
        ).count(),
        "questions": db.Question.objects.filter(kp__classroom_id=class_id).count(),
        "active_questions": db.Question.objects.filter(
            kp__classroom_id=class_id, status="active"
        ).count(),
        "needs_review": db.Question.objects.filter(
            kp__classroom_id=class_id, status="needs_review"
        ).count(),
    }


def student_nav_counts(student_id: str, class_id: str) -> dict[str, int]:
    base_qs = (published_questions(class_id).filter(variant_of__isnull=True,
        evidence__match__in=["exact", "normalized"])
        .exclude(attempts__student_id=student_id))
    todo_base = base_qs.count()
    todo_variants = db.VariantAssignment.objects.filter(
        wrong__student_id=student_id, wrong__classroom_id=class_id,
        cycle_no=F("wrong__cycle_no"), consumed=False, revoked=False,
        question__status="active", question__evidence__match__in=["exact", "normalized"],
    ).exclude(question__evidence__document_id__in=db.Document.objects.filter(
        classroom_id=class_id, publication_enabled=False).values_list("pk", flat=True)).count()
    return {
        "todo": todo_base + todo_variants,
        "history": db.Attempt.objects.filter(
            student_id=student_id, classroom_id=class_id
        ).count(),
        "wrong_open": db.WrongItem.objects.filter(
            student_id=student_id, classroom_id=class_id
        )
        .exclude(state="RESOLVED")
        .count(),
    }
