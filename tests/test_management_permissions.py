"""R6 / P1-10: account roles, own-class objects, invitations, and admin permissions."""
from datetime import datetime, timezone
from io import StringIO

import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

from app.db import models as db


pytestmark = pytest.mark.django_db

PASSWORD = "Example789!"
STUDENT_URL = "/teacher/register/"
TEACHER_URL = "/teacher/register/teacher/"
MANAGE_01 = "/teacher/classes/cls_01/manage/"
MANAGE_02 = "/teacher/classes/cls_02/manage/"
STUDENT_DATA = {
    "username": "newuser",
    "display_name": "测试用户",
    "password1": PASSWORD,
    "password2": PASSWORD,
}
TEACHER_DATA = {
    **STUDENT_DATA,
    "username": "newteacher",
    "course_name": "代数",
    "class_name": "新班",
}


@pytest.fixture(autouse=True)
def demo_data(demo_mode):
    call_command("seed_demo", verbosity=0)


def grant_creator(user):
    permission = Permission.objects.get(
        codename="add_user", content_type__app_label="db", content_type__model="user"
    )
    user.user_permissions.add(permission)
    return permission


def make_admin(
    *, username="admin", staff=True, superuser=False, can_create_teacher=True,
    role=db.Role.STUDENT,
):
    user = db.User.objects.create_user(
        username=username,
        password=PASSWORD,
        display_name="管理员",
        role=role,
        is_staff=staff,
        is_superuser=superuser,
    )
    if can_create_teacher and not superuser:
        grant_creator(user)
    return user


def assert_unchanged(course_count, classroom_count):
    assert db.Course.objects.count() == course_count
    assert db.Classroom.objects.count() == classroom_count


def test_teacher_creation_requires_staff_and_db_add_user(client):
    teacher = db.User.objects.get(pk="t01")
    client.force_login(teacher)
    course_count = db.Course.objects.count()
    classroom_count = db.Classroom.objects.count()

    assert client.get(TEACHER_URL).status_code == 403
    assert client.post(TEACHER_URL, TEACHER_DATA).status_code == 403

    teacher.is_staff = True
    teacher.save(update_fields=["is_staff"])
    assert client.get(TEACHER_URL).status_code == 403
    assert client.post(TEACHER_URL, TEACHER_DATA).status_code == 403

    teacher.is_staff = False
    teacher.save(update_fields=["is_staff"])
    grant_creator(teacher)
    assert client.get(TEACHER_URL).status_code == 403
    assert client.post(TEACHER_URL, TEACHER_DATA).status_code == 403

    assert not db.User.objects.filter(username="newteacher").exists()
    assert_unchanged(course_count, classroom_count)


def test_authorized_admin_creates_teacher_without_admin_flags(client):
    admin = make_admin()
    client.force_login(admin)
    assert client.get(TEACHER_URL).status_code == 200

    response = client.post(TEACHER_URL, TEACHER_DATA)
    assert response.status_code == 302
    teacher = db.User.objects.get(username="newteacher")
    assert teacher.role == db.Role.TEACHER
    assert not teacher.is_staff and not teacher.is_superuser
    assert teacher.groups.count() == 0 and teacher.user_permissions.count() == 0
    assert not teacher.has_perm("db.add_user")
    assert teacher.check_password(PASSWORD)
    classroom = teacher.teaching_classes.get()
    assert classroom.name == "新班" and classroom.course.name == "代数"

    audit = db.ManagementAudit.objects.get(action="teacher_created")
    assert audit.actor_id == admin.pk
    assert audit.target_user_id == teacher.pk
    assert audit.classroom_id == classroom.pk
    assert admin.has_perm("db.add_user")
    assert client.get("/admin/").status_code == 200


def test_teacher_creates_student_only_in_own_class(client):
    teacher = db.User.objects.get(pk="t01")
    client.force_login(teacher)
    course_count = db.Course.objects.count()
    classroom_count = db.Classroom.objects.count()

    response = client.post(STUDENT_URL, {**STUDENT_DATA, "classroom": "cls_01"})
    assert response.status_code == 302
    student = db.User.objects.get(username="newuser")
    assert student.role == db.Role.STUDENT
    assert student.is_active and not student.is_staff and not student.is_superuser
    assert student.groups.count() == 0 and student.user_permissions.count() == 0
    assert list(student.enrolled_classes.values_list("pk", flat=True)) == ["cls_01"]
    assert not student.enrolled_classes.filter(pk="cls_02").exists()
    assert_unchanged(course_count, classroom_count)

    audit = db.ManagementAudit.objects.get(action="student_created")
    assert audit.actor_id == teacher.pk
    assert audit.target_user_id == student.pk
    assert audit.classroom_id == "cls_01"


def test_cross_class_changes_are_rejected_and_history_kept(client):
    teacher = db.User.objects.get(pk="t01")
    student = db.User.objects.get(pk="s03")
    client.force_login(teacher)
    course = db.Course.objects.get(pk="c1")
    kp = db.KnowledgePoint.objects.create(
        kp_id="kp_protect", course=course, classroom_id="cls_02",
        title="受保护知识点", summary="用于检查跨班写入", sources=[],
    )
    question = db.Question.objects.create(
        q_id="q_protect", kp=kp, stem="受保护题目", answer="A", evidence={},
    )
    now = datetime.now(timezone.utc)
    attempt = db.Attempt.objects.create(
        attempt_id="attempt_protect", student=student, classroom_id="cls_02",
        question=question, answer="B", is_correct=False, created_at=now,
    )
    wrong = db.WrongItem.objects.create(
        wrong_id="wrong_protect", student=student, classroom_id="cls_02",
        kp=kp, state="PENDING", first_wrong_at=now, last_event_at=now,
    )

    assert client.post(MANAGE_02, {"action": "invite", "username": "s03"}).status_code == 404
    assert client.post(MANAGE_02, {"action": "remove", "student_id": "s03"}).status_code == 404
    assert client.post(MANAGE_01, {"action": "remove", "student_id": "s03"}).status_code == 404
    assert client.post(MANAGE_01, {"action": "invite", "username": "t02"}).status_code == 302
    assert not db.ClassInvitation.objects.filter(student_id="t02").exists()
    assert list(student.enrolled_classes.values_list("pk", flat=True)) == ["cls_02"]
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()
    assert db.Attempt.objects.filter(pk=attempt.pk).exists()
    assert db.WrongItem.objects.filter(pk=wrong.pk).exists()
    assert not db.ClassInvitation.objects.filter(classroom_id="cls_02").exists()

    # The old action name must not bypass confirmation and insert a membership.
    response = client.post(MANAGE_01, {"action": "add", "username": "s03"})
    assert response.status_code in (302, 400)
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()


def test_existing_student_must_confirm_invitation(client):
    teacher = db.User.objects.get(pk="t01")
    student = db.User.objects.get(pk="s03")
    client.force_login(teacher)

    response = client.post(MANAGE_01, {"action": "invite", "username": "s03"})
    assert response.status_code == 302
    invitation = db.ClassInvitation.objects.get(classroom_id="cls_01", student_id="s03")
    assert invitation.status == db.ClassInvitationStatus.PENDING
    assert invitation.invited_by_id == teacher.pk
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()
    assert list(student.enrolled_classes.values_list("pk", flat=True)) == ["cls_02"]

    client.post(MANAGE_01, {"action": "invite", "username": "s03"})
    assert db.ClassInvitation.objects.filter(classroom_id="cls_01", student_id="s03").count() == 1
    assert db.ManagementAudit.objects.filter(action="invitation_created").count() == 1

    other = Client()
    other.force_login(db.User.objects.get(pk="s01"))
    assert other.post(f"/student/invitations/{invitation.pk}/accept/").status_code == 404
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()

    student_client = Client()
    student_client.force_login(student)
    page = student_client.get("/student/")
    assert page.status_code == 200
    html = page.content.decode("utf-8")
    assert "班级邀请" in html and invitation.classroom.name in html
    assert student_client.get("/student/classes/cls_01/").status_code == 404

    accepted = student_client.post(f"/student/invitations/{invitation.pk}/accept/")
    assert accepted.status_code == 302
    invitation.refresh_from_db()
    assert invitation.status == db.ClassInvitationStatus.ACCEPTED
    assert invitation.responded_at is not None
    assert sorted(student.enrolled_classes.values_list("pk", flat=True)) == ["cls_01", "cls_02"]
    audit = db.ManagementAudit.objects.get(action="invitation_accepted")
    assert audit.actor_id == student.pk
    assert audit.target_user_id == student.pk
    assert audit.classroom_id == "cls_01"


def test_invitation_decline_and_cancel_do_not_add_membership(client):
    teacher = db.User.objects.get(pk="t01")
    student = db.User.objects.get(pk="s03")
    client.force_login(teacher)
    client.post(MANAGE_01, {"action": "invite", "username": "s03"})
    invitation = db.ClassInvitation.objects.get(classroom_id="cls_01", student_id="s03")

    student_client = Client()
    student_client.force_login(student)
    assert student_client.post(f"/student/invitations/{invitation.pk}/decline/").status_code == 302
    invitation.refresh_from_db()
    assert invitation.status == db.ClassInvitationStatus.DECLINED
    assert invitation.responded_at is not None
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()
    assert db.ManagementAudit.objects.filter(action="invitation_declined").exists()
    assert student_client.post(f"/student/invitations/{invitation.pk}/accept/").status_code == 404

    client.post(MANAGE_01, {"action": "invite", "username": "s03"})
    newest = db.ClassInvitation.objects.filter(
        classroom_id="cls_01", student_id="s03", status=db.ClassInvitationStatus.PENDING
    ).get()
    assert newest.pk != invitation.pk
    assert client.post(
        MANAGE_01, {"action": "cancel_invite", "invitation_id": newest.pk}
    ).status_code == 302
    newest.refresh_from_db()
    assert newest.status == db.ClassInvitationStatus.CANCELLED
    assert not db.ClassMembership.objects.filter(classroom_id="cls_01", student_id="s03").exists()
    assert db.ManagementAudit.objects.filter(action="invitation_cancelled").exists()


def test_student_cannot_manage_accounts_or_classes(client):
    student = db.User.objects.get(pk="s01")
    client.force_login(student)
    course_count = db.Course.objects.count()
    classroom_count = db.Classroom.objects.count()
    for url, data in (
        (STUDENT_URL, {**STUDENT_DATA, "classroom": "cls_01"}),
        (TEACHER_URL, TEACHER_DATA),
        (MANAGE_01, {"action": "invite", "username": "s02"}),
        ("/teacher/classes/new/", {"name": "越权班级", "new_course": "越权课程"}),
    ):
        assert client.get(url).status_code == 403, url
        assert client.post(url, data).status_code == 403, url
    assert not db.User.objects.filter(username__in=("newuser", "newteacher")).exists()
    assert not db.ClassInvitation.objects.exists()
    assert_unchanged(course_count, classroom_count)


def test_teacher_cannot_escalate_through_student_form_fields(client):
    teacher = db.User.objects.get(pk="t01")
    client.force_login(teacher)
    permission = Permission.objects.get(
        codename="add_user", content_type__app_label="db", content_type__model="user"
    )
    response = client.post(STUDENT_URL, {
        **STUDENT_DATA,
        "classroom": "cls_01",
        "role": "teacher",
        "is_staff": "1",
        "is_superuser": "1",
        "is_active": "0",
        "user_permissions": [str(permission.pk)],
    })
    assert response.status_code == 302
    student = db.User.objects.get(username="newuser")
    assert student.role == db.Role.STUDENT
    assert student.is_active and not student.is_staff and not student.is_superuser
    assert student.groups.count() == 0 and student.user_permissions.count() == 0
    teacher.refresh_from_db()
    assert not teacher.is_staff and not teacher.is_superuser
    assert not teacher.has_perm("db.add_user")


def test_navigation_shows_management_only_to_authorized_admin(client):
    teacher = db.User.objects.get(pk="t01")
    client.force_login(teacher)
    teacher_page = client.get("/teacher/").content.decode("utf-8")
    assert "/teacher/register/teacher/" not in teacher_page
    assert "/admin/" not in teacher_page
    register_page = client.get(STUDENT_URL).content.decode("utf-8")
    assert "注册教师" not in register_page

    admin = make_admin()
    client.force_login(admin)
    page = client.get("/student/").content.decode("utf-8")
    assert "/admin/" in page
    assert "/teacher/register/teacher/" in page
    admin_register = client.get(TEACHER_URL)
    assert admin_register.status_code == 200
    assert "注册教师" in admin_register.content.decode("utf-8")


def test_check_admin_access_command_reports_no_lockout():
    with pytest.raises(CommandError):
        call_command("check_admin_access", verbosity=0)
    make_admin(username="guardian")
    output = StringIO()
    call_command("check_admin_access", stdout=output)
    text = output.getvalue()
    assert "guardian" in text
    assert "1" in text


def test_admin_entry_and_readonly_audit_pages(client):
    admin = make_admin(username="superadmin", superuser=True)
    client.force_login(admin)
    for url in (
        "/admin/",
        "/admin/db/user/",
        "/admin/db/user/add/",
        "/admin/db/classinvitation/",
        "/admin/db/managementaudit/",
    ):
        assert client.get(url).status_code == 200, url

    teacher = db.User.objects.get(pk="t01")
    client.force_login(teacher)
    assert client.post(
        STUDENT_URL, {**STUDENT_DATA, "username": "auditstudent", "classroom": "cls_01"}
    ).status_code == 302
    client.force_login(admin)
    audit_page = client.get("/admin/db/managementaudit/").content.decode("utf-8")
    assert "创建学生账号" in audit_page
    assert "student_created" in audit_page
