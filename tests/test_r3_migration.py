"""MIG-02–06: migrate a synthetic db.0005 database without erasing history."""
import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone


@pytest.mark.django_db(transaction=True)
def test_legacy_duplicates_stop_then_preserve_history_on_upgrade(tmp_path):
    old = [("db", "0005_review_execution")]
    new = [("db", "0006_question_fingerprint")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes("db")
    MigrationExecutor(connection).migrate(old)
    apps = MigrationExecutor(connection).loader.project_state(old).apps
    model = lambda name: apps.get_model("db", name)
    try:
        user = model("User")
        user.objects.create(id="teacher", username="teacher", role="teacher", password="test-hash")
        user.objects.create(id="student", username="student", role="student", password="test-hash")
        model("Course").objects.create(id="course", name="course")
        model("Classroom").objects.create(class_id="class", course_id="course", teacher_id="teacher", name="class")
        model("ClassMembership").objects.create(classroom_id="class", student_id="student")
        for version in (1, 2):
            file = tmp_path / f"v{version}.pptx"
            file.write_bytes(f"synthetic-{version}".encode())
            model("Document").objects.create(document_id=f"doc{version}", classroom_id="class",
                course_id="course", uploaded_by_id="teacher", file_type="pptx", version=version,
                original_name="lesson.pptx", stored_path=str(file))
            model("KnowledgePoint").objects.create(kp_id=f"kp{version}", course_id="course",
                classroom_id="class", title=f"kp{version}", summary="text", sources=[{
                    "document_id": f"doc{version}", "page": version, "quote": f"quote{version}"}])
        questions = model("Question")
        for qid, kp, stem, answer, status in [
            ("q1", "kp1", "duplicate", "A", "active"),
            ("q2", "kp2", "duplicate", "A", "active"),
            ("q3", "kp1", "conflict", "A", "active"),
            ("q4", "kp2", "conflict", "B", "active"),
            ("old-rejected", "kp1", "old", "A", "rejected"),
        ]:
            questions.objects.create(q_id=qid, kp_id=kp, stem=stem, answer=answer, status=status,
                evidence={"document_id": "doc1" if kp == "kp1" else "doc2",
                          "page": 1 if kp == "kp1" else 2, "quote": f"source-{kp}"})
            model("QuestionOption").objects.create(question_id=qid, option_id="A", text="synthetic option", order=0)
        now = timezone.now()
        model("Attempt").objects.create(attempt_id="attempt", student_id="student", classroom_id="class",
            question_id="q1", answer="A", is_correct=True, created_at=now)
        model("WrongItem").objects.create(wrong_id="wrong", student_id="student", classroom_id="class",
            kp_id="kp1", state="PENDING", first_wrong_at=now, last_event_at=now)
        model("WrongEvent").objects.create(wrong_id="wrong", at=now, type="OPEN", cycle_no=1,
            attempt_id="attempt", detail="synthetic history")
        names = ("User", "Course", "Classroom", "ClassMembership", "Document", "KnowledgePoint",
                 "Question", "QuestionOption", "Attempt", "WrongItem", "WrongEvent")
        snapshots = {name: list(model(name).objects.order_by("pk").values()) for name in names}

        with pytest.raises(RuntimeError, match="同班开放题重复或冲突") as error:
            MigrationExecutor(connection).migrate(new)
        message = str(error.value)
        assert all(value in message for value in ("class", "q1", "q2", "q3", "q4"))
        assert ("db", "0006_question_fingerprint") not in MigrationRecorder(connection).applied_migrations()
        assert {name: list(model(name).objects.order_by("pk").values()) for name in names} == snapshots
        with connection.cursor() as cursor:
            assert "one_active_stem_per_class" not in connection.introspection.get_constraints(cursor, "app_question")

        # An operator resolves each duplicate group, leaving the historical rows intact.
        questions.objects.filter(pk__in=["q2", "q4"]).update(status="rejected")
        expected = {name: list(model(name).objects.order_by("pk").values()) for name in names}
        MigrationExecutor(connection).migrate(new)
        current = MigrationExecutor(connection).loader.project_state(new).apps
        for name in names:
            fields = list(snapshots[name][0]) if snapshots[name] else []
            assert list(current.get_model("db", name).objects.order_by("pk").values(*fields)) == expected[name]
        migrated_questions = current.get_model("db", "Question").objects
        assert migrated_questions.get(pk="old-rejected").status == "rejected"
        assert migrated_questions.get(pk="q2").status == "rejected"
        assert migrated_questions.get(pk="q1").scope_id == "class"
        assert len(migrated_questions.get(pk="q1").stem_fingerprint) == 64
        assert all((tmp_path / f"v{v}.pptx").read_bytes() == f"synthetic-{v}".encode() for v in (1, 2))
    finally:
        # Restore the latest schema even when an assertion fails before manual resolution.
        if ("db", "0006_question_fingerprint") not in MigrationRecorder(connection).applied_migrations():
            model("Question").objects.filter(pk__in=["q2", "q4"]).update(status="rejected")
        MigrationExecutor(connection).migrate(latest)
