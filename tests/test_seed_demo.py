"""seed_demo 预置账号与班级的幂等性、密码保留与跨班归属单测。"""

from __future__ import annotations

from io import StringIO

import pytest
from django.contrib.auth import authenticate
from django.core.management import call_command

from app.db.models import ClassMembership, Classroom, Course, User


pytestmark = pytest.mark.usefixtures("demo_mode")


def run_seed(**options) -> None:
    call_command("seed_demo", stdout=StringIO(), **options)


@pytest.mark.django_db
def test_seed_creates_accounts_and_classes() -> None:
    run_seed()

    assert User.objects.count() == 5
    assert Classroom.objects.count() == 2
    assert Course.objects.filter(pk="c1").exists()
    assert ClassMembership.objects.count() == 3

    assert User.objects.get(pk="t01").role == "teacher"
    assert User.objects.get(pk="s01").role == "student"
    assert Classroom.objects.get(pk="cls_01").teacher_id == "t01"
    assert sorted(Classroom.objects.get(pk="cls_01").student_ids) == ["s01", "s02"]
    assert Classroom.objects.get(pk="cls_02").student_ids == ["s03"]

    assert authenticate(username="t01", password="Demo1234!") is not None
    assert authenticate(username="s01", password="Demo1234!") is not None


@pytest.mark.django_db
def test_seed_is_idempotent() -> None:
    run_seed()
    run_seed()

    assert User.objects.count() == 5
    assert Classroom.objects.count() == 2
    assert ClassMembership.objects.count() == 3


@pytest.mark.django_db
def test_seed_preserves_existing_password_by_default() -> None:
    run_seed()
    t01 = User.objects.get(pk="t01")
    t01.set_password("changed-password")
    t01.save(update_fields=["password"])

    run_seed()

    assert authenticate(username="t01", password="changed-password") is not None
    assert authenticate(username="t01", password="Demo1234!") is None


@pytest.mark.django_db
def test_seed_can_reset_passwords() -> None:
    run_seed()
    t01 = User.objects.get(pk="t01")
    t01.set_password("changed-password")
    t01.save(update_fields=["password"])

    run_seed(reset_passwords=True)

    assert authenticate(username="t01", password="Demo1234!") is not None
