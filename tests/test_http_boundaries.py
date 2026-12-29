"""Django HTTP 边界回归：角色、班级、CSRF 与学生题面投影。"""
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import Client

from app.db import models


@pytest.fixture
def boundary_course(demo_mode, db, settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    call_command("seed_demo", stdout=StringIO())
    source = {"document_id": "doc-bound", "page": 1, "block_id": "b1",
              "start": 0, "end": 8, "quote": "SECRET_QUOTE_BOUNDARY", "match": "exact"}
    kp = models.KnowledgePoint.objects.create(kp_id="K-bound", course_id="c1",
        classroom_id="cls_01", title="题目", summary="知识点", sources=[source], difficulty=0.5)
    q = models.Question.objects.create(q_id="Q-bound", kp=kp,
        stem='题干 <script>STEM_MARKER</script>', answer="A", evidence=source, difficulty=0.5)
    for i, letter in enumerate("ABCD"):
        models.QuestionOption.objects.create(question=q, option_id=letter,
            text='选项 <b>OPTION_MARKER</b>' if letter == "A" else f"选项{letter}",
            why_wrong="SECRET_MISCONCEPTION_BOUNDARY" if letter != "A" else "", order=i)
    return q


def logged(user, *, csrf=False):
    client = Client(enforce_csrf_checks=csrf)
    client.force_login(models.User.objects.get(pk=user))
    return client


@pytest.mark.parametrize("path", [
    "/teacher/", "/teacher/classes/cls_01/questions/", "/teacher/classes/cls_01/report/",
    "/student/", "/student/classes/cls_01/questions/Q-bound/",
    "/student/classes/cls_01/wrong-items/", "/student/classes/cls_01/review/",
])
def test_anonymous_is_redirected(boundary_course, path):
    response = Client().get(path)
    assert response.status_code == 302
    assert "/login/" in response.url


@pytest.mark.parametrize("user,path", [
    ("s01", "/teacher/"), ("s01", "/teacher/classes/cls_01/questions/"),
    ("t01", "/student/"), ("t01", "/student/classes/cls_01/questions/Q-bound/"),
])
def test_wrong_role_is_forbidden(boundary_course, user, path):
    assert logged(user).get(path).status_code == 403


@pytest.mark.parametrize("user,path", [
    ("t02", "/teacher/classes/cls_01/questions/"),
    ("t02", "/teacher/classes/cls_01/report/"),
    ("s03", "/student/classes/cls_01/questions/Q-bound/"),
    ("s03", "/student/classes/cls_01/wrong-items/"),
    ("s03", "/student/classes/cls_01/review/"),
])
def test_other_class_is_not_visible(boundary_course, user, path):
    assert logged(user).get(path).status_code == 404


def test_student_question_projection_and_html_escaping(boundary_course):
    response = logged("s01").get("/student/classes/cls_01/questions/Q-bound/")
    assert response.status_code == 200
    body = response.content.decode()
    assert "SECRET_QUOTE_BOUNDARY" not in body
    assert "SECRET_MISCONCEPTION_BOUNDARY" not in body
    assert "&lt;script&gt;STEM_MARKER&lt;/script&gt;" in body
    assert "&lt;b&gt;OPTION_MARKER&lt;/b&gt;" in body
    assert "<script>STEM_MARKER</script>" not in body
    view = response.context["question"]
    assert not hasattr(view, "answer") and not hasattr(view, "evidence")
    assert all(not hasattr(option, "why_wrong") for option in view.options)


def test_csrf_and_nonowner_attempt_access(boundary_course):
    client = logged("s01", csrf=True)
    page = client.get("/student/classes/cls_01/questions/Q-bound/")
    assert page.status_code == 200
    url = "/student/classes/cls_01/questions/Q-bound/submit/"
    payload = {"attempt_id": "attempt-bound", "selected_option": "B", "latency_s": "1"}
    assert client.post(url, payload).status_code == 403
    assert not models.Attempt.objects.filter(pk="attempt-bound").exists()
    token = client.cookies["csrftoken"].value
    assert client.post(url, payload, HTTP_X_CSRFTOKEN=token).status_code == 200
    assert models.Attempt.objects.filter(pk="attempt-bound", student_id="s01").exists()
    own = "/student/classes/cls_01/attempts/attempt-bound/followup/"
    assert client.get(own).status_code == 200
    assert logged("s02").get(own).status_code == 404
    wrong = models.WrongItem.objects.get(student_id="s01")
    assert logged("s02").get(f"/student/classes/cls_01/wrong-items/{wrong.pk}/continue/").status_code == 404


def test_teacher_review_csrf_and_cross_class_post(boundary_course):
    url = "/teacher/classes/cls_01/questions/Q-bound/review/"
    teacher = logged("t01", csrf=True)
    assert teacher.get("/teacher/classes/cls_01/questions/").status_code == 200
    assert teacher.post(url, {"decision": "rejected"}).status_code == 403
    boundary_course.refresh_from_db()
    assert boundary_course.status == "active"
    outsider = logged("t02", csrf=True)
    assert outsider.get("/teacher/").status_code == 200
    # 取合法令牌后再检查对象授权，避免把 CSRF 拒绝误当作班级隔离。
    token = outsider.cookies["csrftoken"].value
    assert outsider.post(url, {"decision": "rejected"}, HTTP_X_CSRFTOKEN=token).status_code == 404
    boundary_course.refresh_from_db()
    assert boundary_course.status == "active"
