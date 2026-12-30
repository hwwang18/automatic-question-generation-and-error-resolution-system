import pytest
from django.core.management import call_command
from django.test import Client
from app.db.models import ClassInvitation, Classroom, Course, User

pytestmark = pytest.mark.django_db
NEW = "/teacher/classes/new/"
MANAGE = "/teacher/classes/cls_01/manage/"


@pytest.fixture
def teacher(demo_mode, client):
    call_command("seed_demo", verbosity=0)
    client.force_login(User.objects.get(username="t01"))
    return client


def test_class_lifecycle(teacher):
    before = Course.objects.count()
    original = Classroom.objects.get(pk="cls_01")
    page = teacher.post(NEW, {"name": "第三班", "course": original.course_id}, follow=True)
    cls = Classroom.objects.get(name="第三班")
    url = page.request["PATH_INFO"]
    assert Course.objects.count() == before and page.context["nav_sidebar_class"] == cls
    assert teacher.get("/teacher/").context["primary_card"]["cls"].class_id == cls.pk
    assert teacher.get("/teacher/register/").context["form"].initial["classroom"] == cls.pk
    teacher.post(url, {"action": "rename", "name": "新班名"})
    for _ in range(2):
        teacher.post(url, {"action": "invite", "username": "s01"})
    invitation = ClassInvitation.objects.get(classroom=cls, student_id="s01")
    assert invitation.status == "pending"
    assert cls.students.count() == 0
    student = Client()
    student.force_login(User.objects.get(pk="s01"))
    assert student.post(
        f"/student/invitations/{invitation.pk}/accept/"
    ).status_code == 302
    assert cls.students.count() == 1
    assert teacher.get("/teacher/").context["totals"]["students"] == 2
    assert "新班名" in teacher.get(url).content.decode()
    teacher.post(url, {"action": "remove", "student_id": "s01"})
    assert not cls.students.exists() and original.students.filter(pk="s01").exists()
    assert teacher.post(NEW, {"name": "四班", "new_course": "代数"}).status_code == 302
    assert Classroom.objects.get(name="四班").course.name == "代数"


def test_class_boundaries(teacher):
    foreign = MANAGE.replace("cls_01", "cls_02")
    for action in ("add", "remove", "rename"):
        assert teacher.post(foreign, {"action": action}).status_code == 404
    assert teacher.post(MANAGE, {"action": "remove", "student_id": "s03"}).status_code == 404
    teacher.post(MANAGE, {"action": "add", "username": "t02"})
    assert not User.objects.get(pk="t02").enrolled_classes.exists()
    assert not ClassInvitation.objects.filter(student_id="t02").exists()
    course = Course.objects.create(name="不可选")
    assert teacher.post(NEW, {"name": "越权", "course": course.pk}).context["form"].errors
    teacher.force_login(User.objects.get(pk="s01"))
    for url in (NEW, MANAGE):
        assert teacher.get(url).status_code == 403
        assert teacher.post(url, {}).status_code == 403
