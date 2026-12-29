"""CR-20261229-01 / P1-04. File SQLite, isolated HTTP clients, no real model."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.db import connections
from django.test import Client
from django.utils import timezone

from app.db import models as db
from app.modules.resolver import review_service
from app.queries.student import resolve_review_task_action
from app.repositories.teacher import DjangoTeacherRepository
from app.services.publication import set_publication
from app.worker import online
from tests.test_student_flow import course
from tests.test_variant_scheduling import flow, candidate, BASE, SCOPE

URL = BASE + "attempts/a0/followup/"
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def quick(settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def test_queue_poll_logout_and_independent_builder(flow, client):
    build = db.BuildJob.objects.create(job_id="paused", document_id="doc_01",
        course_id="c1", classroom_id="cls_01", status="running", run_token="held")
    candidate(flow, 1)
    response = client.post(URL, HTTP_HX_REQUEST="true")
    assert response.status_code == 202 and "生成中" in response.content.decode()
    url = response["Location"]
    assert client.get(url).status_code == 202
    assert not flow.llm.calls and db.Attempt.objects.get(pk="a0").is_correct is False
    client.logout()
    assert online.run_once(flow)
    assert db.BuildJob.objects.get(pk=build.pk).status == "running"
    assert db.OnlineJob.objects.get().status == "done"
    client.force_login(db.User.objects.get(pk="s02"))
    assert client.get(url).status_code == 404
    client.force_login(db.User.objects.get(pk="s01"))
    calls = len(flow.llm.calls)
    assert "练习即时变式" in client.get(url).content.decode()
    assert db.Feedback.objects.get().misconception in client.get(BASE + "history/").content.decode()
    assert client.post(URL).status_code == 200
    assert len(flow.llm.calls) == calls and db.OnlineJob.objects.count() == 1


def test_simultaneous_post_and_claim(flow):
    clients = [Client(), Client()]
    for client in clients:
        client.force_login(db.User.objects.get(pk="s01"))
    barrier = Barrier(2)
    def race(fn):
        def call(index):
            try:
                barrier.wait(timeout=10)
                return fn(index)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(call, range(2)))
    replies = race(lambda i: clients[i].post(URL))
    assert [r.status_code for r in replies] == [202, 202]
    assert replies[0]["Location"] == replies[1]["Location"]
    assert db.OnlineJob.objects.count() == 1
    claimed = [j for j in race(lambda i: online.claim()) if j]
    assert len(claimed) == 1 and claimed[0].token
    candidate(flow, 2)
    online.execute(claimed[0], flow)
    assert db.VariantAssignment.objects.count() == db.Feedback.objects.count() == 1
    assert not online.run_once(flow)


def test_restart_reclaims_expired_lease_and_fences_late_result(flow, client):
    client.post(URL)
    old = online.claim()
    db.OnlineJob.objects.update(lease_until=timezone.now() - timedelta(seconds=1))
    current = online.claim()
    assert old.pk == current.pk and old.token != current.token
    online.execute(old, flow)
    assert not flow.llm.calls
    candidate(flow, 3)
    online.execute(current, flow)
    assert db.OnlineJob.objects.get().status == "done"
    assert db.Feedback.objects.count() == db.VariantAssignment.objects.count() == 1


@pytest.mark.parametrize("change", ["reopen", "disable", "removed"])
def test_late_response_is_discarded(flow, client, change, monkeypatch):
    candidate(flow, 4)
    url = client.post(URL)["Location"]
    original = flow.llm.generate_json
    def intercept(**kwargs):
        result = original(**kwargs)
        if change == "reopen":
            db.WrongItem.objects.update(cycle_no=2, generation_token="", last_event_at=timezone.now())
        elif change == "disable":
            set_publication("cls_01", "doc_01", False)
        else:
            db.ClassMembership.objects.filter(student_id="s01", classroom_id="cls_01").delete()
        return result
    monkeypatch.setattr(flow.llm, "generate_json", intercept)
    before = db.WrongEvent.objects.count()
    assert online.run_once(flow)
    assert db.OnlineJob.objects.get().status == "cancelled"
    assert not db.Feedback.objects.exists() and not db.VariantAssignment.objects.exists()
    assert db.WrongEvent.objects.count() == before
    if change != "removed":
        assert "未投放" in client.get(url).content.decode()


def test_bounded_retry_and_visible_fallback(flow, client, monkeypatch, settings):
    settings.ONLINE_MAX_RUNS = 2
    def unavailable(**kwargs):
        raise OSError("offline")
    monkeypatch.setattr(flow.llm, "generate_json", unavailable)
    url = client.post(URL)["Location"]
    assert online.run_once(flow) and online.run_once(flow) and not online.run_once(flow)
    job = db.OnlineJob.objects.get()
    assert (job.status, job.runs) == ("failed", 2)
    assert db.WrongItem.objects.count() == db.Attempt.objects.count() == 1
    assert db.Feedback.objects.get().degraded and not db.VariantAssignment.objects.exists()
    assert "判分已保存" in client.get(url).content.decode()
    assert "判分已保存" in client.get(BASE + "history/").content.decode()


def test_queue_limit_and_deadline(flow, client, settings):
    settings.ONLINE_USER_LIMIT = 1
    client.post(URL)
    assert client.post(URL, {"intent": "practice"}).status_code == 429
    db.OnlineJob.objects.update(deadline=timezone.now() - timedelta(seconds=1))
    assert not online.run_once(flow)
    assert db.OnlineJob.objects.get().status == "failed"
    assert db.Feedback.objects.get().degraded and not flow.llm.calls


def test_stop_during_variant_does_not_publish(flow, client, monkeypatch):
    candidate(flow, 5)
    client.post(URL)
    original = flow.llm.generate_json
    def pause(**kwargs):
        data = original(**kwargs)
        if kwargs["module"] == "A2":
            set_publication("cls_01", "doc_01", False)
            set_publication("cls_01", "doc_01", True)
        return data
    monkeypatch.setattr(flow.llm, "generate_json", pause)
    assert online.run_once(flow)
    assert db.OnlineJob.objects.get().status == "cancelled"
    assert not db.Question.objects.filter(variant_of__isnull=False).exists()
    assert not db.VariantAssignment.objects.exists()
    assert not db.WrongItem.objects.get().generation_token


def test_explicit_recovery_after_revocation(flow, client):
    candidate(flow, 6)
    response = client.post(URL, {"intent": "practice"})
    assert response.status_code == 202 and online.run_once(flow)
    first = db.VariantAssignment.objects.get()
    first.revoked = True
    first.save(update_fields=["revoked"])
    candidate(flow, 7)
    retry = client.post(URL, {"intent": "practice"})
    assert retry.status_code == 202 and online.run_once(flow)
    assert db.OnlineJob.objects.get().assignment_id != first.pk
    assert db.VariantAssignment.objects.filter(revoked=False).count() == 1


def reject_original():
    DjangoTeacherRepository().record_question_review(
        class_id="cls_01", q_id="Q07", decision="rejected", reviewer_id="t01")


@pytest.mark.parametrize("asynchronous", [True, False])
def test_auto_after_completed_assignment_revoked(flow, client, asynchronous):
    candidate(flow, 10)
    assert client.post(URL).status_code == 202 and online.run_once(flow)
    old = db.VariantAssignment.objects.get()
    reject_original()
    old.refresh_from_db()
    assert old.revoked and not old.consumed
    candidate(flow, 11)
    if asynchronous:
        assert client.post(URL).status_code == 202 and online.run_once(flow)
        fresh_id = db.OnlineJob.objects.get(status="done").assignment_id
    else:
        result = flow.complete_followup(**SCOPE, attempt_id="a0")
        fresh_id = result.next_variant.variant_assignment_id
    fresh = db.VariantAssignment.objects.get(revoked=False, consumed=False)
    assert fresh.pk == fresh_id and fresh.pk != old.pk and fresh.question.status == "active"
    assert db.Attempt.objects.get(pk="a0").question.status == "rejected"


def test_reject_older_source_cancels_shared_lease_and_can_restart(flow):
    from tests.test_variant_scheduling import misses
    misses(flow, 1)
    latest = db.Attempt.objects.get(pk="a1")
    assert db.WrongItemSource.objects.count() == 2
    job = online.enqueue(latest)
    running = online.claim()
    assert running.pk == job.pk and running.attempt.question_id != "Q07"
    reject_original()
    job.refresh_from_db()
    assert job.status == "cancelled" and not job.token
    assert not db.WrongItem.objects.get().generation_token
    candidate(flow, 12)
    assert online.enqueue(latest).status == "queued"
    replacement = online.claim()
    online.execute(running, flow)
    assert db.WrongItem.objects.get().generation_token == replacement.token
    online.execute(replacement, flow)
    job.refresh_from_db()
    assert job.status == "done" and job.assignment_id
    assert db.Attempt.objects.count() == 2


def test_lost_wrong_token_never_finishes_done(flow):
    online.enqueue(db.Attempt.objects.get(pk="a0"))
    job = online.claim()
    db.WrongItem.objects.update(generation_token="replacement")
    online.execute(job, flow)
    job.refresh_from_db()
    assert job.status == "cancelled" and not flow.llm.calls
    assert db.WrongItem.objects.get().generation_token == "replacement"


def first_review_action():
    _, plan = review_service.build_student_review(**SCOPE)
    task = db.ReviewTask.objects.filter(plan_id=plan.plan_id).first()
    action = resolve_review_task_action(**SCOPE, task_id=task.pk)
    assert action["action"] == "followup"
    return action


@pytest.mark.parametrize("interrupt", ["before_finish", "after_commit"])
def test_assignment_commit_and_worker_interruption(flow, monkeypatch, interrupt):
    class WorkerStopped(BaseException):
        pass

    candidate(flow, 20)
    action = first_review_action()
    task = action["task"]
    job = online.enqueue(action["source"], action["intent"], task)
    running = online.claim()
    original_generate = flow._generate

    def stop_before_finish(job, status, *args, **kwargs):
        assert status == "done"
        assert db.ReviewTask.objects.get(pk=task.pk).assignment_id
        assert db.WrongItem.objects.get().generation_token == job.token
        raise WorkerStopped()

    def stop_after_commit(*args, **kwargs):
        assert original_generate(*args, **kwargs).next_variant
        raise WorkerStopped()

    with monkeypatch.context() as patch:
        if interrupt == "before_finish":
            patch.setattr(online, "_finish", stop_before_finish)
        else:
            patch.setattr(flow, "_generate", stop_after_commit)
        with pytest.raises(WorkerStopped):
            online.execute(running, flow)

    job.refresh_from_db()
    task.refresh_from_db()
    if interrupt == "before_finish":
        assert job.status == "running" and job.token == running.token
        assert not task.assignment_id and not db.VariantAssignment.objects.exists()
        assert not db.Question.objects.filter(variant_of__isnull=False).exists()
        assert db.WrongItem.objects.get().generation_token == running.token
        db.OnlineJob.objects.filter(pk=job.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        assert online.run_once(flow)
    job.refresh_from_db()
    task.refresh_from_db()
    assert job.status == "done" and job.assignment_id == task.assignment_id
    assert db.VariantAssignment.objects.get().pk == job.assignment_id
    assert not job.token and not db.WrongItem.objects.get().generation_token
    assert online.claim() is None


def test_source_changes_between_review_resolution_and_admission(flow):
    action = first_review_action()
    old, task = action["source"], action["task"]
    flow.handle_submission(**SCOPE, attempt_id="new-source", q_id="Q07",
                           selected_option="B", latency_s=1)
    db.WrongItemSource.objects.filter(attempt=old).update(created_at=timezone.now() - timedelta(days=1))
    assert online.enqueue(old, action["intent"], task) is None
    assert not flow.complete_followup(**SCOPE, attempt_id=old.pk, intent=action["intent"],
                                      review_task_id=task.pk).next_variant
    assert not db.OnlineJob.objects.exists() and not flow.llm.calls
    fresh = resolve_review_task_action(**SCOPE, task_id=task.pk)
    assert fresh["source"].pk == "new-source"
    candidate(flow, 21)
    job = online.enqueue(fresh["source"], fresh["intent"], task)
    assert online.run_once(flow)
    job.refresh_from_db()
    task.refresh_from_db()
    assert job.status == "done" and job.assignment_id == task.assignment_id
    assert db.VariantAssignment.objects.get().pk == task.assignment_id


def test_review_without_variant_cannot_finish_done(flow):
    flow.llm.responses["A3"] = {
        "misconception": "只看训练表现", "why_wrong": "忽视验证表现",
        "evidence": "训练与验证", "contrast": "同时看训练和验证", "hint": "对照两个数据集",
    }
    action = first_review_action()
    job = online.enqueue(action["source"], action["intent"], action["task"])
    assert online.run_once(flow)
    job.refresh_from_db()
    assert not db.Feedback.objects.get(attempt=job.attempt).degraded
    assert job.status == "degraded" and not job.assignment_id
    assert db.ReviewTask.objects.get(pk=job.review_task_id).status == "pending"
