"""R5 / MIG-01: db.0008 adds evaluation evidence without rewriting history."""
from datetime import datetime, timezone

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
import pytest


@pytest.mark.django_db(transaction=True)
def test_evaluation_migration_preserves_existing_rows_and_adds_no_fabricated_runs():
    old = [("db", "0007_online_and_attempts")]
    new = [("db", "0008_evaluation_evidence")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes("db")
    MigrationExecutor(connection).migrate(old)
    apps = MigrationExecutor(connection).loader.project_state(old).apps
    model = lambda name: apps.get_model("db", name)
    now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    try:
        model("User").objects.create(id="teacher", username="teacher", role="teacher",
                                     password="test-hash")
        model("User").objects.create(id="student", username="student", role="student",
                                     password="test-hash")
        model("Course").objects.create(id="course", name="course")
        model("Classroom").objects.create(class_id="class", course_id="course",
                                          teacher_id="teacher", name="class")
        model("ClassMembership").objects.create(classroom_id="class", student_id="student")
        model("Document").objects.create(
            document_id="doc", classroom_id="class", course_id="course",
            uploaded_by_id="teacher", file_type="pptx", version=1,
            original_name="lesson.pptx", stored_path="/tmp/lesson.pptx",
        )
        model("BuildJob").objects.create(
            job_id="job", document_id="doc", classroom_id="class", course_id="course",
            status="succeeded", diagnostics={
                "run_id": "old-run", "extraction": {"exact_count": 1},
                "history": [{"run_id": "older-run"}],
            },
        )
        model("KnowledgePoint").objects.create(
            kp_id="kp", course_id="course", classroom_id="class",
            title="kp", summary="summary", sources=[],
        )
        model("Question").objects.create(
            q_id="q1", kp_id="kp", stem="stem", answer="A", status="active",
            evidence={"document_id": "doc", "page": 1, "block_id": "b1",
                      "start": 0, "end": 1, "quote": "q", "match": "exact"},
        )
        model("Attempt").objects.create(
            attempt_id="attempt", student_id="student", classroom_id="class",
            question_id="q1", answer="B", is_correct=False, created_at=now,
        )
        model("WrongItem").objects.create(
            wrong_id="wrong", student_id="student", classroom_id="class",
            kp_id="kp", state="PENDING", cycle_no=1,
            first_wrong_at=now, last_event_at=now,
        )
        model("WrongEvent").objects.create(
            wrong_id="wrong", at=now, type="OPEN", cycle_no=1,
            attempt_id="attempt", detail="synthetic history",
        )
        model("ReviewReport").objects.create(
            report_id="report", student_id="student", course_id="course",
            classroom_id="class", generated_at=now, summary={"total": 1},
        )
        model("ReviewPlan").objects.create(
            plan_id="plan", student_id="student", classroom_id="class",
            rounds=[{"round": 1}], estimate_min=5, report_id="report",
        )
        model("ReviewTask").objects.create(
            plan_id="plan", wrong_id="wrong", cycle_no=1, round_no=1, position=1,
            document_id="doc", publication_version=0, available_at=now,
        )
        names = (
            "User", "Course", "Classroom", "ClassMembership", "Document",
            "BuildJob", "KnowledgePoint", "Question", "Attempt", "WrongItem",
            "WrongEvent", "ReviewReport", "ReviewPlan", "ReviewTask",
        )
        snapshots = {
            name: list(model(name).objects.order_by("pk").values())
            for name in names
        }
        assert snapshots["BuildJob"][0]["diagnostics"]["history"]

        MigrationExecutor(connection).migrate(new)
        assert ("db", "0008_evaluation_evidence") in MigrationRecorder(
            connection
        ).applied_migrations()
        current = MigrationExecutor(connection).loader.project_state(new).apps
        for name in names:
            fields = list(snapshots[name][0]) if snapshots[name] else []
            assert list(
                current.get_model("db", name).objects.order_by("pk").values(*fields)
            ) == snapshots[name]
        assert current.get_model("db", "BuildExecution").objects.count() == 0
        assert current.get_model("db", "Question").objects.get(pk="q1").build_execution_id is None
        assert current.get_model("db", "BuildJob").objects.get(pk="job").diagnostics == {
            "run_id": "old-run", "extraction": {"exact_count": 1},
            "history": [{"run_id": "older-run"}],
        }
    finally:
        MigrationExecutor(connection).migrate(latest)
