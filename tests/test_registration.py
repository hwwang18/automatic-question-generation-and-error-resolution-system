import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command

from app.db.models import User

pytestmark = pytest.mark.django_db
URL = "/teacher/register/"
DATA = dict(username="newuser", display_name="测试用户", password1="Example789!", password2="Example789!")


@pytest.fixture(autouse=True)
def seed(demo_mode):
    call_command("seed_demo", verbosity=0)


def test_permissions(client):
    for url in (URL, URL + "teacher/"):
        assert client.post(url, DATA).status_code == 302
    client.force_login(User.objects.get(username="s01"))
    for url in (URL, URL + "teacher/"):
        assert client.get(url).status_code == client.post(url, DATA).status_code == 403
    assert not User.objects.filter(username="newuser").exists()


def test_student_scope_and_validation(client):
    client.force_login(User.objects.get(username="t01"))
    assert b"cls_02" not in client.get(URL).content
    for overrides in ({"classroom": "cls_02"}, {"password2": "wrong"},
                      {"password1": "short", "password2": "short"}, {"username": "t01"}):
        data = {**DATA, "classroom": "cls_01", **overrides}
        page = client.post(URL, data)
        assert page.status_code == 200 and page.context["form"].errors
        assert DATA["password1"].encode() not in page.content
    assert User.objects.count() == 5
    r = client.post(URL, dict(DATA, classroom="cls_01", is_superuser=1, role="teacher"))
    assert r.status_code == 302
    u = User.objects.get(username="newuser")
    assert u.is_student and not u.is_superuser and not u.is_staff
    assert u.enrolled_classes.get().pk == "cls_01"
    assert client.login(username=u.username, password=DATA["password1"])


def test_admin_creates_teacher_who_can_enroll_student(client):
    admin = User.objects.create_user(
        username="admin", password=DATA["password1"], role="student", is_staff=True
    )
    admin.user_permissions.add(
        Permission.objects.get(
            codename="add_user", content_type__app_label="db", content_type__model="user"
        )
    )
    client.force_login(admin)
    r = client.post(URL + "teacher/", dict(DATA, course_name="代数", class_name="一班"))
    assert r.status_code == 302
    u = User.objects.get(username="newuser")
    assert u.is_teacher and not u.is_staff
    classroom = u.teaching_classes.get()
    assert classroom.course.name == "代数"
    assert client.login(username=u.username, password=DATA["password1"])
    assert client.get("/teacher/").status_code == 200
    assert client.post(URL, dict(DATA, username="newstudent", classroom=classroom.pk)).status_code == 302
    assert classroom.students.get().username == "newstudent"
