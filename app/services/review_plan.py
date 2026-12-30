"""持久化复习任务及其投放约束。"""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from app.core.ids import new_id
from app.core.schemas import PolicyConfig, ReviewRound
from app.db import models as db
from app.services.publication import version


def active_plan(student_id, class_id):
    return db.ReviewPlan.objects.filter(student_id=student_id, classroom_id=class_id,
        executable=True, superseded=False).order_by("-created_at", "-pk").first()


HISTORICAL_STATUSES = ("active", "rejected")


def latest_source(wrong):
    from app.services.publication import disabled_ids
    # Historical evidence is not permission to serve the original question.
    return wrong.sources.filter(
        cycle_no=wrong.cycle_no, attempt__question__status__in=HISTORICAL_STATUSES
    ).exclude(
        attempt__question__evidence__document_id__in=disabled_ids(wrong.classroom_id)
    ).select_related("attempt__question").order_by("-created_at", "-pk").first()


def source_attempt(wrong):
    source = latest_source(wrong)
    return source.attempt if source else None


def create_plan(report, ranked, policy, *, link_report=True):
    previous = db.ReviewPlan.objects.filter(
        student_id=report.student_id, classroom_id=report.classroom_id,
        executable=True, superseded=False,
    )
    old_tasks = db.ReviewTask.objects.filter(plan__in=previous, status="pending")
    db.VariantAssignment.objects.filter(
        pk__in=old_tasks.values("assignment_id"), consumed=False).update(revoked=True)
    old_tasks.update(status="invalid")
    previous.update(superseded=True)
    plan = db.ReviewPlan.objects.create(plan_id=new_id(), executable=True,
        student_id=report.student_id, classroom_id=report.classroom_id,
        report=report if link_report else None)
    items = db.WrongItem.objects.in_bulk(
        [entry["wrong_id"] for entry in ranked if entry.get("wrong_id")])
    now = timezone.now()
    delay = timedelta(days=max(0, int(getattr(settings, "REVIEW_REVISIT_DAYS", 7))))
    remaining = min(20, max(0, policy.session_max_questions))
    tasks, rounds = [], []
    for number, goal in enumerate(("消解薄弱知识点", "巩固已消解知识点", "回访已消解知识点"), 1):
        selected = []
        for entry in ranked:
            if not remaining or (number > 1 and len(selected) >= (4 if number == 2 else 2)):
                break
            wrong = items.get(entry.get("wrong_id"))
            if wrong is None or (wrong.state == "RESOLVED") != (number > 1):
                continue
            attempt = source_attempt(wrong)
            if attempt is None:
                continue
            document_id = attempt.question.evidence.get("document_id")
            revision = version(document_id)
            if revision is None or not document_id:
                continue
            count = 1
            if number == 1 and wrong.state in ("PENDING", "BLOCKED"):
                count = min(remaining, max(0, wrong.max_variants - wrong.variant_count))
            if not count:
                continue
            available_at = now
            if number == 3:
                available_at = (wrong.resolved_at or now) + delay
            for _ in range(count):
                tasks.append(db.ReviewTask(plan=plan, wrong=wrong, cycle_no=wrong.cycle_no,
                    round_no=number, position=len(tasks) + 1, document_id=document_id,
                    publication_version=revision, available_at=available_at))
            remaining -= count
            selected.append(wrong)
        rounds.append(ReviewRound(round=number, goal=goal,
            kp_ids=[item.kp_id for item in selected], wrong_ids=[item.pk for item in selected],
            count=sum(task.round_no == number for task in tasks)).model_dump())
    db.ReviewTask.objects.bulk_create(tasks)
    plan.rounds = rounds
    plan.estimate_min = 2 * len(tasks)
    plan.save(update_fields=["rounds", "estimate_min"])
    return plan


def task_status(task, wrong):
    if task.status != "pending":
        return task.status
    if (task.plan.superseded or task.cycle_no != wrong.cycle_no
            or version(task.document_id) != task.publication_version):
        return "invalid"
    if task.round_no == 1 and wrong.state == "RESOLVED":
        return "skipped"
    if task.round_no > 1 and wrong.state != "RESOLVED":
        return "invalid"
    return "pending"


def first_ready(task, wrong):
    if task.wrong_id != wrong.pk or task_status(task, wrong) != "pending":
        return None
    now = timezone.now()
    if task.available_at > now:
        return None
    earlier = task.plan.tasks.filter(wrong=wrong, cycle_no=wrong.cycle_no, status="pending",
                                     available_at__lte=now, position__lt=task.position)
    for candidate in earlier.order_by("position"):
        if task_status(candidate, wrong) == "pending":
            return candidate
    return task


def can_start(task_id, wrong, document_id, *, attempt_id=None):
    task = db.ReviewTask.objects.select_related("plan").filter(pk=task_id).first()
    if not task or task.document_id != document_id or first_ready(task, wrong) != task:
        return False
    if attempt_id is None:
        return True
    source = latest_source(wrong)
    return source is not None and source.attempt_id == attempt_id


def attach_assignment(task_id, wrong, assignment):
    task = db.ReviewTask.objects.select_related("plan").get(pk=task_id)
    if (first_ready(task, wrong) != task
            or assignment.question.evidence.get("document_id") != task.document_id):
        return False
    if task.assignment_id == assignment.pk:
        return True
    if task.assignment_id and not db.VariantAssignment.objects.filter(
        pk=task.assignment_id, revoked=True, consumed=False,
    ).exists():
        return False
    if db.ReviewTask.objects.filter(assignment=assignment).exclude(pk=task.pk).exists():
        return False
    return bool(db.ReviewTask.objects.filter(pk=task.pk, status="pending",
        assignment_id=task.assignment_id).update(assignment=assignment))


def replan_review_plan(student_id, class_id, review_service):
    """在同一事务内按最新复盘报告重建学生可执行计划。"""
    with transaction.atomic():
        db.ClassMembership.objects.filter(student_id=student_id,
            classroom_id=class_id).update(student_id=F("student_id"))
        report = db.ReviewReport.objects.filter(student_id=student_id,
            classroom_id=class_id, summary__attempts__gt=0).first()
        if report:
            policy = PolicyConfig()
            ranked, _ = review_service.rank_student(student_id, class_id, policy)
            create_plan(report, ranked, policy, link_report=False)
