from dataclasses import replace
import os
import subprocess
import sys

import pytest

from app.core.schemas import ExtractionMetrics
from app.worker.runner import (BuildJobTask, CourseBuildWorker, InMemoryBuildJobStore,
                               StaleBuildRun, _scoped_id, worker_instance_lock)


def test_stale_run_cannot_change_progress_or_results():
    store = InMemoryBuildJobStore()
    task = BuildJobTask(job_id="j", document_id="d", class_id="c", course_id="x", file_path="", file_type="pptx")
    store.enqueue(task)
    old = store.claim_next_queued_job()
    store.mark_stale_running_jobs_interrupted()
    store.retry("j")
    new = store.claim_next_queued_job()
    assert old.run_token != new.run_token
    with pytest.raises(StaleBuildRun):
        store.update_job_progress("j", status="failed", progress_stage="failed", run_token=old.run_token)
    with pytest.raises(StaleBuildRun):
        store.commit_build_results(job_id="j", document_id="d", kps=[], questions=[], metrics=ExtractionMetrics(document_id="d"), run_token=old.run_token)
    assert store.jobs["j"].status == "running"
    assert "d" not in store.questions_by_doc


def test_cross_kp_dedup(kp, question):
    other = kp.model_copy(update={"kp_id": "other"})
    class Author:
        def generate_questions_for_kp(self, item, *args, **kwargs):
            return [question.model_copy(update={"kp_id": item.kp_id, "stem": "重复，题干！" if item.kp_id == kp.kp_id else "重复题干"})]
    worker = CourseBuildWorker(store=InMemoryBuildJobStore(), llm=None, author=Author())
    assert len(worker._generate_questions_concurrently([kp, other], [], 1)) == 1


def test_scoped_ids_are_bounded_and_separate():
    assert _scoped_id("q", "a" * 64, "same") != _scoped_id("q", "b" * 64, "same")
    assert len(_scoped_id("q", "a" * 64, "same")) <= 64


def test_worker_lock_excludes_another_process(settings):
    code = "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); import django; django.setup(); from app.worker.runner import worker_instance_lock; "
    code += f"\nfrom django.conf import settings; settings.DATABASES['default']['NAME'] = {str(settings.DATABASES['default']['NAME'])!r}\nwith worker_instance_lock(): pass\n"
    with worker_instance_lock():
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ.copy())
    assert result.returncode != 0
    assert "Worker" in result.stderr
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ.copy())
    assert result.returncode == 0, result.stderr

@pytest.mark.django_db(transaction=True)
def test_orm_stale_run_cannot_commit_or_save_blocks():
    from django.contrib.auth import get_user_model
    from app.db import models as db
    from app.core.schemas import ParseReport
    from app.worker.runner import DjangoBuildJobStore
    user = get_user_model().objects.create_user(username="build-test", password="BuildFixture!82")
    course = db.Course.objects.create(name="course")
    classroom = db.Classroom.objects.create(class_id="c", course=course, name="class", teacher=user)
    doc = db.Document.objects.create(document_id="doc", classroom=classroom, course=course, file_type="pptx", original_name="a.pptx", stored_path="a", uploaded_by=user)
    job = db.BuildJob.objects.create(job_id="job", document=doc, classroom=classroom, course=course)
    store = DjangoBuildJobStore()
    old = store.claim_next_queued_job()
    assert store.claim_next_queued_job() is None
    db.BuildJob.objects.filter(pk=job.pk).update(status="queued", run_token="")
    new = store.claim_next_queued_job()
    assert old.run_token != new.run_token
    with pytest.raises(StaleBuildRun):
        store.save_parsed_blocks("doc", [], ParseReport(document_id="doc", file_type="pptx", total_pages=1), job_id="job", run_token=old.run_token)
    with pytest.raises(StaleBuildRun):
        store.commit_build_results(job_id="job", document_id="doc", kps=[], questions=[], metrics=ExtractionMetrics(document_id="doc"), run_token=old.run_token)
    doc.refresh_from_db()
    job.refresh_from_db()
    assert doc.page_count == 0
    assert job.status == "running" and job.run_token == new.run_token


@pytest.mark.django_db
def test_sqlite_temp_store_is_memory():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("PRAGMA temp_store;")
        # SQLite 返回 2 表示 MEMORY 模式（0=DEFAULT, 1=FILE, 2=MEMORY）
        assert cursor.fetchone()[0] == 2


def test_worker_lock_uses_db_directory_for_file_db(tmp_path, settings):
    db_file = tmp_path / "demo.sqlite3"
    original_name = settings.DATABASES["default"]["NAME"]
    settings.DATABASES["default"]["NAME"] = str(db_file)
    code = (
        "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); "
        "import django; django.setup(); from app.worker.runner import worker_instance_lock; "
        f"\nfrom django.conf import settings; settings.DATABASES['default']['NAME'] = {str(db_file)!r}\n"
        "with worker_instance_lock(): pass\n"
    )
    try:
        with worker_instance_lock():
            lock_files = list(tmp_path.glob(".course-build-*.lock"))
            assert len(lock_files) == 1
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ.copy())
            assert result.returncode != 0
            assert "Worker" in result.stderr
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=os.environ.copy())
        assert result.returncode == 0, result.stderr
    finally:
        settings.DATABASES["default"]["NAME"] = original_name
