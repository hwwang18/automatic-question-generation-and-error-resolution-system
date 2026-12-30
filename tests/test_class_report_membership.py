"""TC-P0-02-01～08：班报仅统计当前成员，保留离班历史。"""

import pytest
from django.utils import timezone

from app.db import models as db
from app.modules.resolver import review_service

pytestmark = pytest.mark.django_db


def make_class(name, students):
    classroom = db.Classroom.objects.create(
        class_id=name, name=name, course=db.Course.objects.create(name=name),
        teacher=db.User.objects.create(username=f"teacher-{name}", role="teacher"),
    )
    classroom.students.add(*students)
    kp = db.KnowledgePoint.objects.create(
        kp_id=f"K{name}", classroom=classroom, course=classroom.course, title="知识点",
    )
    return db.Question.objects.create(q_id=f"Q{name}", kp=kp, stem="题干", answer="A")


@pytest.fixture
def students():
    return [db.User.objects.create(username=name) for name in ("甲", "乙", "丙")]


def answer(q, student, option="B", state="PENDING"):
    classroom = q.kp.classroom
    now = timezone.now()
    db.Attempt.objects.create(
        attempt_id=f"at-{db.Attempt.objects.count()}", classroom=classroom,
        student=student, question=q, answer=option, is_correct=option == q.answer,
        created_at=now,
    )
    if option != q.answer:
        db.WrongItem.objects.get_or_create(
            student=student, classroom=classroom, kp=q.kp,
            defaults=dict(wrong_id=f"{q.pk}-{student.username}", state=state,
                          first_wrong_at=now, last_event_at=now),
        )


def report(q):
    result = review_service.build_class_report(class_id=q.kp.classroom_id)
    row, = result.kp_weakness
    assert row["students"] == result.students
    return result, row


def test_01_two_departures_do_not_inflate_rates(students):
    q = make_class("a", students)
    for student in students:
        answer(q, student)
    q.kp.classroom.students.remove(*students[1:])
    result, row = report(q)
    assert result.students == row["unresolved_count"] == 1
    assert row["unresolved_rate"] == row["recent_wrong_rate"] == 1
    assert db.WrongItem.objects.count() == db.Attempt.objects.count() == 3


def test_02_only_wrong_student_leaves(students):
    q = make_class("a", students)
    answer(q, students[0])
    q.kp.classroom.students.remove(students[0])
    result, row = report(q)
    assert result.students == 2
    assert row["unresolved_count"] == row["unresolved_rate"] == row["recent_wrong_rate"] == 0
    assert row["top_wrong_option"] is None


def test_03_empty_class_keeps_bank_quality(client, students):
    q = make_class("a", students)
    answer(q, students[0])
    q.kp.classroom.students.clear()
    result, row = report(q)
    assert result.students == 0 and result.item_quality["active"] == 1
    assert row["unresolved_rate"] is row["stubborn_rate"] is row["recent_wrong_rate"] is None
    assert row["unresolved_count"] == 0 and row["top_wrong_option"] is None
    client.force_login(q.kp.classroom.teacher)
    response = client.get("/teacher/classes/a/report/")
    assert response.status_code == 200 and response.content.decode().count("未评测") >= 2


def test_04_departed_stubborn_history(students):
    q = make_class("a", students[:2])
    answer(q, students[0], state="STUBBORN")
    q.kp.classroom.students.remove(students[0])
    result, row = report(q)
    assert result.students == 1 and row["stubborn_count"] == row["stubborn_rate"] == 0
    assert db.WrongItem.objects.get().state == "STUBBORN"


def test_05_departed_blocked_history(students):
    q = make_class("a", students[:2])
    answer(q, students[0], state="BLOCKED")
    q.kp.classroom.students.remove(students[0])
    result, row = report(q)
    assert result.students == 1
    assert row["blocked"] == result.item_quality["blocked"] == row["unresolved_count"] == 0
    assert db.WrongItem.objects.get().state == "BLOCKED"


def test_06_wrong_option_ranking_excludes_departures(students):
    q = make_class("a", students[:2])
    answer(q, students[0], "B")
    answer(q, students[0], "B")
    answer(q, students[1], "C")
    assert report(q)[1]["top_wrong_option"] == "B"
    q.kp.classroom.students.remove(students[0])
    _, row = report(q)
    assert row["top_wrong_option"] == "C" and row["top_wrong_question"] == q.pk
    assert row["top_wrong_count"] == 1


def test_07_rejoining_restores_history_once(students):
    q = make_class("a", students[:1])
    answer(q, students[0])
    q.kp.classroom.students.remove(students[0])
    assert report(q)[1]["unresolved_count"] == 0
    q.kp.classroom.students.add(students[0])
    result, row = report(q)
    assert result.students == row["unresolved_count"] == 1
    assert row["top_wrong_option"] == "B"
    assert db.WrongItem.objects.count() == db.Attempt.objects.count() == 1


def test_08_same_student_two_classes(students):
    a, b = (make_class(name, students[:1]) for name in ("a", "b"))
    answer(a, students[0])
    answer(b, students[0], "A")
    first, row_a = report(a)
    second, row_b = report(b)
    assert first.students == second.students == 1
    assert row_a["unresolved_rate"] == 1 and row_b["unresolved_rate"] == 0
    assert row_a["top_wrong_option"] == "B" and row_b["top_wrong_option"] is None
