"""R6 / MIG: db.0009 must not remove an existing admin's permissions."""
import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client

from app.db import models as db


PASSWORD = "Example789!"


@pytest.mark.django_db(transaction=True)
def test_r6_migration_preserves_admin_and_creates_teacher():
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes("db")
    previous = [("db", "0008_evaluation_evidence")]
    executor.migrate(previous)
    try:
        old = executor.loader.project_state(previous).apps
        User = old.get_model("db", "User")
        Permission = old.get_model("auth", "Permission")
        admin = User.objects.create_user(
            username="oldadmin", password=PASSWORD, display_name="旧管理员",
            role=db.Role.STUDENT, is_staff=True,
        )
        admin_id = admin.pk
        permission = Permission.objects.get(
            codename="add_user", content_type__app_label="db", content_type__model="user"
        )
        admin.user_permissions.add(permission)
        saved_permission_ids = sorted(
            admin.user_permissions.values_list("id", flat=True)
        )
        teacher = User.objects.create_user(
            username="oldteacher", password=PASSWORD, role=db.Role.TEACHER
        )
        student = User.objects.create_user(
            username="oldstudent", password=PASSWORD, role=db.Role.STUDENT
        )
        teacher_id = teacher.pk
        student_id = student.pk
        course = old.get_model("db", "Course").objects.create(id="oldcourse", name="旧课程")
        classroom = old.get_model("db", "Classroom").objects.create(
            class_id="oldclass", course=course, name="旧班", teacher=teacher
        )
        old.get_model("db", "ClassMembership").objects.create(classroom=classroom, student=student)

        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        admin = db.User.objects.get(pk=admin_id)
        assert admin.is_staff and not admin.is_superuser
        assert sorted(admin.user_permissions.values_list("id", flat=True)) == saved_permission_ids
        assert admin.has_perm("db.add_user")
        assert list(
            db.ClassMembership.objects.filter(classroom_id="oldclass")
            .values_list("student_id", flat=True)
        ) == [student_id]
        assert db.Classroom.objects.get(pk="oldclass").teacher_id == teacher_id

        fresh = Client()
        assert fresh.login(username="oldadmin", password=PASSWORD)
        response = fresh.post("/teacher/register/teacher/", {
            "username": "newteacher",
            "display_name": "新教师",
            "password1": PASSWORD,
            "password2": PASSWORD,
            "course_name": "新课程",
            "class_name": "新班",
        })
        assert response.status_code == 302
        created = db.User.objects.get(username="newteacher")
        assert created.role == db.Role.TEACHER
        assert not created.is_staff and not created.is_superuser
        assert db.Classroom.objects.filter(teacher=created, name="新班").exists()
        assert db.ManagementAudit.objects.filter(
            action="teacher_created", actor=admin
        ).exists()
    finally:
        MigrationExecutor(connection).migrate(latest)
