"""Durable follow-up queue. Run independently of the document builder."""
import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from app.core.ids import new_id
from app.core.orchestrator import DefaultSubmissionOrchestrator
from app.db import models as db
from app.services.publication import version
from app.services.review_plan import HISTORICAL_STATUSES, can_start

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "running")
EXPIRED = "生成已超时，判分已保存。请从错题本继续。"


class QueueFull(Exception):
    pass


class StaleJob(Exception):
    pass


def _fallback(job):
    db.Feedback.objects.get_or_create(attempt_id=job.attempt_id, defaults={
        "feedback_id": new_id(), "misconception": "本次讲解暂不可用，作答和判分已保存。",
        "hint": "请对照课件原文和所选选项，稍后从错题本继续。", "degraded": True,
    })


def _finish(job, status, message="", assignment_id=None):
    updated = db.OnlineJob.objects.filter(pk=job.pk, status=job.status, token=job.token).update(
        status=status, message=message, token="", lease_until=None, assignment_id=assignment_id)
    if updated and job.token:
        db.WrongItem.objects.filter(pk=job.wrong_id, generation_token=job.token).update(
            generation_until=None, generation_token="")
    return updated


def _current(job, *, check_event=True):
    wrong = db.WrongItem.objects.filter(pk=job.wrong_id, cycle_no=job.cycle_no).first()
    if (wrong is None or (check_event and wrong.last_event_at != job.event_at)
            or (check_event and job.status == "running" and wrong.generation_token != job.token)
            or version(job.document_id) != job.publication_version
            or not db.ClassMembership.objects.filter(student_id=wrong.student_id,
                                                     classroom_id=wrong.classroom_id).exists()
            or not db.Attempt.objects.filter(pk=job.attempt_id, question__status__in=HISTORICAL_STATUSES,
                student_id=wrong.student_id, classroom_id=wrong.classroom_id).exists()):
        return False
    if job.review_task_id and not can_start(
            job.review_task_id, wrong, job.document_id, attempt_id=job.attempt_id):
        return False
    return True


def check_lease(job):
    now = timezone.now()
    if not db.OnlineJob.objects.filter(pk=job.pk, status="running", token=job.token,
            lease_until__gt=now, deadline__gt=now).exists() or not _current(job):
        raise StaleJob()


def finish_assignment(job, assignment_id):
    """Run inside the assignment transaction. A lost lease rolls back publication."""
    check_lease(job)
    if not _finish(job, "done", assignment_id=assignment_id):
        raise StaleJob()


def _expire(job, now):
    if not _current(job):
        _finish(job, "cancelled", "课件或错题已变化，旧结果未投放。")
    elif job.deadline <= now or job.runs >= settings.ONLINE_MAX_RUNS:
        if _finish(job, "failed", EXPIRED):
            _fallback(job)
    else:
        _finish(job, "queued")


@transaction.atomic
def enqueue(attempt, intent="auto", review_task=None):
    """The caller has authenticated the attempt. Re-read its scope before admission."""
    attempt = db.Attempt.objects.select_related("question").get(pk=attempt.pk)
    if attempt.is_correct or attempt.question.status not in HISTORICAL_STATUSES:
        return None
    wrong = db.WrongItem.objects.filter(student_id=attempt.student_id,
        classroom_id=attempt.classroom_id, kp_id=attempt.question.kp_id).first()
    doc = attempt.question.evidence.get("document_id")
    revision = version(doc)
    if not wrong or revision is None or not doc:
        return None
    if intent not in {"retest", "practice", "revisit", "recover"}:
        intent = "auto"
    task_id = review_task.pk if review_task else None
    if task_id and not can_start(task_id, wrong, doc, attempt_id=attempt.pk):
        return None
    key = hashlib.sha256(json.dumps([attempt.pk, wrong.cycle_no, revision, intent, task_id]).encode()).hexdigest()
    now = timezone.now()
    existing = db.OnlineJob.objects.filter(request_key=key).first()
    if existing:
        if existing.status in ACTIVE and existing.deadline <= now:
            _expire(existing, now)
            existing.refresh_from_db()
        revoked = (existing.status == "done" and existing.assignment_id
                   and existing.assignment.revoked and not existing.assignment.consumed)
        retryable = existing.status == "cancelled" or revoked
        if intent != "auto":
            retryable = retryable or existing.status in {"failed", "degraded"} or (
                existing.status == "done" and not existing.assignment_id)
        if not retryable:
            return existing
    active = db.OnlineJob.objects.filter(attempt__student_id=attempt.student_id,
                                        status__in=ACTIVE, deadline__gt=now)
    if active.count() >= settings.ONLINE_USER_LIMIT:
        raise QueueFull()
    deadline = now + timedelta(seconds=settings.ONLINE_DEADLINE_SECONDS)
    if existing:
        db.OnlineJob.objects.filter(pk=existing.pk).update(
            status="queued", runs=0, deadline=deadline, event_at=wrong.last_event_at,
            assignment_id=None, message="")
        existing.refresh_from_db()
        return existing
    return db.OnlineJob.objects.create(job_id=new_id(), request_key=key,
        attempt=attempt, wrong=wrong, cycle_no=wrong.cycle_no, event_at=wrong.last_event_at,
        document_id=doc, publication_version=revision, intent=intent, review_task=review_task,
        deadline=deadline)


@transaction.atomic
def claim():
    now = timezone.now()
    jobs = db.OnlineJob.objects
    expired = jobs.filter(status__in=ACTIVE).filter(Q(deadline__lte=now) |
        Q(status="running", lease_until__lte=now))
    for job in expired.order_by("deadline")[:32]:
        _expire(job, now)
    running = jobs.filter(status="running")
    if running.count() >= settings.ONLINE_CONCURRENCY:
        return None
    available = jobs.filter(status="queued", deadline__gt=now).exclude(
        wrong_id__in=running.values("wrong_id")).filter(
        Q(wrong__generation_until__isnull=True) | Q(wrong__generation_until__lte=now))
    job = available.order_by("created_at", "pk").first()
    if not job:
        return None
    if not _current(job):
        _finish(job, "cancelled", "课件、成员或错题已变化，未投放。")
        return None
    token = new_id()
    until = min(job.deadline, now + timedelta(seconds=settings.ONLINE_LEASE_SECONDS))
    if not jobs.filter(pk=job.pk, status="queued", runs=job.runs).update(
            status="running", runs=job.runs + 1, token=token, lease_until=until):
        return None
    db.WrongItem.objects.filter(pk=job.wrong_id).update(generation_token=token, generation_until=until)
    return jobs.select_related("attempt__question__kp", "wrong").get(pk=job.pk)


def execute(job, service=None):
    service = service or DefaultSubmissionOrchestrator()
    try:
        check_lease(job)
        result = service._generate(job.attempt, job.wrong, job.intent, job.publication_version,
                                   job.review_task_id, online_job=job)
        if result.next_variant:
            # finish_assignment committed the result together with the binding.
            return
        with transaction.atomic():
            now = timezone.now()
            if not _current(job, check_event=False):
                raise StaleJob()
            if now >= job.lease_until:
                _expire(job, now)
                return
            degraded = job.review_task_id is not None or (result.feedback and result.feedback.degraded)
            _finish(job, "degraded" if degraded else "done")
    except StaleJob:
        with transaction.atomic():
            now = timezone.now()
            if now >= job.lease_until:
                _expire(job, now)
            else:
                _finish(job, "cancelled", "课件或错题已变化，旧结果未投放。")
    except Exception:
        logger.exception("在线任务执行失败 job=%s", job.pk)
        with transaction.atomic():
            _expire(job, timezone.now())


def run_once(service=None):
    if not db.OnlineJob.objects.filter(status__in=ACTIVE).exists():
        return False
    job = claim()
    if job is None:
        return False
    execute(job, service)
    return True


def _loop():
    while True:
        close_old_connections()
        try:
            if not run_once():
                time.sleep(0.4)
        except Exception:
            logger.exception("在线任务轮询失败")
            time.sleep(1)


def serve():
    with ThreadPoolExecutor(max_workers=settings.ONLINE_CONCURRENCY) as pool:
        list(pool.map(lambda _: _loop(), range(settings.ONLINE_CONCURRENCY)))
