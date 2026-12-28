"""变式题作答后右侧答题卡应重新渲染，已消费的变式入口不得残留。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from django.test import Client

from app.db import models as db
from tests.test_student_flow import course  # noqa: F401  (pytest fixture)


@pytest.mark.django_db
def test_rail_refresh_removes_consumed_variant(course):  # noqa: F811
    base = course
    variant = db.Question.objects.create(
        q_id="Q07-V1",
        kp=base.kp,
        stem="变式题：哪种情况是过拟合？",
        answer="A",
        evidence=base.evidence,
        variant_of=base,
        variant_axis="context",
        difficulty=0.5,
        status="active",
    )
    for index, option in enumerate("ABCD"):
        db.QuestionOption.objects.create(
            question=variant,
            option_id=option,
            text=f"变式选项{option}",
            why_wrong="忽视验证表现" if option != "A" else "",
            order=index,
        )
    now = datetime.now(timezone.utc)
    wrong = db.WrongItem.objects.create(
        wrong_id="W-V1",
        student_id="s01",
        classroom_id="cls_01",
        kp_id=base.kp_id,
        state="PENDING",
        cycle_no=1,
        first_wrong_at=now,
        last_event_at=now,
    )
    assignment = db.VariantAssignment.objects.create(
        assignment_id="VA-V1",
        wrong=wrong,
        cycle_no=1,
        question=variant,
        kind="practice",
    )

    client = Client()
    client.force_login(db.User.objects.get(pk="s01"))

    rail_url = "/student/classes/cls_01/rail/?current=Q07-V1"
    before = client.get(rail_url)
    assert before.status_code == 200
    before_html = before.content.decode("utf-8")
    assert "variant-strip" in before_html
    assert "Q07-V1" in before_html

    question_page = client.get("/student/classes/cls_01/questions/Q07-V1/")
    assert question_page.status_code == 200
    html = question_page.content.decode("utf-8")
    assert 'hx-trigger="rail-refresh from:body"' in html
    assert "/student/classes/cls_01/rail/" in html
    assert "rail-refresh" in html

    # 模拟该变式已被消费：刷新题单后不应再出现旧变式入口
    assignment.consumed = True
    assignment.save(update_fields=["consumed"])
    after = client.get(rail_url)
    assert after.status_code == 200
    after_html = after.content.decode("utf-8")
    assert "variant-strip" not in after_html
    assert "variant-pill" not in after_html


@pytest.mark.django_db
def test_rail_endpoint_requires_student_access(course):  # noqa: F811
    client = Client()
    client.force_login(db.User.objects.get(pk="t01"))
    assert client.get("/student/classes/cls_01/rail/").status_code == 403

    client.force_login(db.User.objects.get(pk="s03"))
    assert client.get("/student/classes/cls_01/rail/").status_code == 404
