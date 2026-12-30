"""账号、角色与对象级权限单测（登录、403/404、跨班隔离、装饰器）。"""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.http import Http404
from django.test import Client, RequestFactory

from app.auth.permissions import (
    DjangoAuthService,
    NotAuthenticated,
    role_required,
)
from app.db.models import (
    Classroom,
    KnowledgePoint,
    Question,
    QuestionOption,
    User,
)

ANCHOR = {
    "document_id": "doc_01",
    "page": 5,
    "block_id": "p5-b2",
    "start": 0,
    "end": 30,
    "quote": "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。",
    "match": "exact",
    "occurrence": 0,
}


@pytest.fixture
def seeded(demo_mode, db) -> dict:
    call_command("seed_demo", stdout=StringIO())
    course_id = "c1"
    kp = KnowledgePoint.objects.create(
        kp_id="K07",
        course_id=course_id,
        classroom_id="cls_01",
        title="过拟合",
        summary="训练误差低、验证误差高。",
        sources=[ANCHOR],
        primary=0,
        difficulty=0.55,
    )
    question = Question.objects.create(
        q_id="Q07-1",
        kp=kp,
        stem="某模型训练准确率 99%，验证准确率 62%。下列判断最恰当的是？",
        answer="A",
        evidence=ANCHOR,
        difficulty=0.55,
        status="active",
    )
    for option_id, text, why in [
        ("A", "存在明显过拟合", None),
        ("B", "模型太简单，欠拟合", "把验证差误读成容量不足"),
        ("C", "训练准确率高说明模型很好", "忽略验证指标"),
        ("D", "数据存在噪声，与模型无关", "不能由现象直接推出"),
    ]:
        QuestionOption.objects.create(
            question=question, option_id=option_id, text=text, why_wrong=why or ""
        )

    kp2 = KnowledgePoint.objects.create(
        kp_id="K09",
        course_id=course_id,
        classroom_id="cls_02",
        title="正则化",
        summary="在损失函数中加入复杂度惩罚。",
        sources=[ANCHOR],
        primary=0,
        difficulty=0.5,
    )
    Question.objects.create(
        q_id="Q09-1",
        kp=kp2,
        stem="正则化的主要作用是？",
        answer="A",
        evidence=ANCHOR,
        difficulty=0.5,
        status="active",
    )
    return {
        "t01": User.objects.get(pk="t01"),
        "t02": User.objects.get(pk="t02"),
        "s01": User.objects.get(pk="s01"),
        "s02": User.objects.get(pk="s02"),
        "s03": User.objects.get(pk="s03"),
        "kp": kp,
        "question": question,
    }


def test_teacher_can_access_own_class(seeded) -> None:
    service = DjangoAuthService()
    classroom = service.get_authorized_class(seeded["t01"], "cls_01")
    assert classroom.class_id == "cls_01"
    assert sorted(classroom.student_ids) == ["s01", "s02"]


def test_teacher_cannot_access_other_class(seeded) -> None:
    service = DjangoAuthService()
    with pytest.raises(Http404):
        service.get_authorized_class(seeded["t01"], "cls_02")


def test_student_membership_and_cross_class(seeded) -> None:
    service = DjangoAuthService()
    assert service.get_authorized_class(seeded["s01"], "cls_01").class_id == "cls_01"
    with pytest.raises(Http404):
        service.get_authorized_class(seeded["s03"], "cls_01")
    with pytest.raises(Http404):
        service.get_authorized_class(seeded["s01"], "cls_02")


def test_unknown_class_is_404(seeded) -> None:
    service = DjangoAuthService()
    with pytest.raises(Http404):
        service.get_authorized_class(seeded["t01"], "cls_missing")


def test_assert_role_403_and_anonymous(seeded) -> None:
    service = DjangoAuthService()
    with pytest.raises(PermissionDenied):
        service.assert_role(seeded["s01"], "teacher")
    with pytest.raises(NotAuthenticated):
        service.assert_role(AnonymousUser(), "teacher")


def test_student_question_access_rules(seeded) -> None:
    service = DjangoAuthService()
    question = service.assert_student_question_access(seeded["s01"], "cls_01", "Q07-1")
    assert question.q_id == "Q07-1"
    assert question.answer == "A"

    # 同班另一名学生也能看到本班开放题目
    assert service.assert_student_question_access(seeded["s02"], "cls_01", "Q07-1")

    # 跨班、未开放、被退回的题目一律 404
    with pytest.raises(Http404):
        service.assert_student_question_access(seeded["s01"], "cls_01", "Q09-1")

    seeded["question"].status = "rejected"
    seeded["question"].save(update_fields=["status"])
    with pytest.raises(Http404):
        service.assert_student_question_access(seeded["s01"], "cls_01", "Q07-1")

    # 教师不能调用学生接口（角色不符 403）
    with pytest.raises(PermissionDenied):
        service.assert_student_question_access(seeded["t01"], "cls_01", "Q07-1")


def test_teacher_question_access(seeded) -> None:
    service = DjangoAuthService()
    seeded["question"].status = "needs_review"
    seeded["question"].save(update_fields=["status"])

    assert service.get_teacher_question(seeded["t01"], "cls_01", "Q07-1").q_id == "Q07-1"
    with pytest.raises(Http404):
        service.get_teacher_question(seeded["t02"], "cls_01", "Q07-1")
    with pytest.raises(Http404):
        service.get_teacher_question(seeded["t01"], "cls_01", "Q09-1")


def test_role_decorator_redirects_anonymous() -> None:
    factory = RequestFactory()

    @role_required("teacher")
    def view(request):
        return "ok"

    request = factory.get("/teacher/")
    request.user = AnonymousUser()
    response = view(request)
    assert response.status_code == 302
    assert response["Location"].startswith("/login/?next=")


def test_role_decorator_403_and_pass(seeded) -> None:
    factory = RequestFactory()

    @role_required("teacher")
    def view(request):
        return "ok"

    student_request = factory.get("/teacher/")
    student_request.user = seeded["s01"]
    with pytest.raises(PermissionDenied):
        view(student_request)

    teacher_request = factory.get("/teacher/")
    teacher_request.user = seeded["t01"]
    assert view(teacher_request) == "ok"


@pytest.mark.django_db
def test_login_wrong_password_creates_no_session(demo_mode) -> None:
    call_command("seed_demo", stdout=StringIO())
    client = Client()

    response = client.post("/login/", {"username": "t01", "password": "wrong"})
    assert response.status_code == 200
    assert "账号或密码错误" in response.content.decode("utf-8")
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_login_logout_flow(demo_mode) -> None:
    call_command("seed_demo", stdout=StringIO())
    client = Client()

    assert client.get("/login/").status_code == 200
    response = client.post("/login/", {"username": "t01", "password": "Demo1234!"})
    assert response.status_code == 302
    assert response["Location"] == "/"
    assert client.session["_auth_user_id"] == "t01"

    home = client.get("/")
    assert home.status_code in (200, 302)

    logout = client.post("/logout/")
    assert logout.status_code == 302
    assert logout["Location"] == "/login/"
    assert client.get("/").status_code == 302


@pytest.mark.django_db
def test_login_page_validates_csrf() -> None:
    client = Client(enforce_csrf_checks=True)
    response = client.post("/login/", {"username": "t01", "password": "Demo1234!"})
    assert response.status_code == 403


def test_classroom_and_question_schema_conversion(seeded) -> None:
    classroom = Classroom.objects.get(pk="cls_01").to_schema()
    assert classroom.class_id == "cls_01"
    assert classroom.course_id == "c1"
    assert set(classroom.student_ids) == {"s01", "s02"}

    question = seeded["question"].to_schema()
    assert [option.id for option in question.options] == ["A", "B", "C", "D"]
    assert question.evidence.document_id == "doc_01"
    assert question.evidence.match == "exact"

    # 学生端安全视图不含答案与错因
    from app.core.schemas import StudentQuestionView

    dumped = StudentQuestionView.from_question(question).model_dump()
    assert "answer" not in dumped
    assert all("why_wrong" not in option for option in dumped["options"])
    assert json.dumps(dumped, ensure_ascii=False)
