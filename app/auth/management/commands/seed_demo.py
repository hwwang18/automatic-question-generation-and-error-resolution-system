"""幂等预置演示账号与班级（成员乙）。

用法::

    python manage.py seed_demo
    python manage.py seed_demo --password 'Demo1234!' --reset-passwords

幂等规则（《项目概述》§3.3.2 / FR-02）：
- 以 ``username`` 为唯一键；重复执行不会重复建号；
- 默认**不覆盖已有密码与学习记录**；只有 ``--reset-passwords`` 才重置密码；
- 班级、课程与成员关系可重复执行，缺失即补齐。
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from app.db.models import ClassMembership, Classroom, Course, Role, User

DEMO_USERS = [
    # (user_id, username, display_name, role)
    ("t01", "t01", "张老师", Role.TEACHER),
    ("t02", "t02", "李老师", Role.TEACHER),
    ("s01", "s01", "王同学", Role.STUDENT),
    ("s02", "s02", "陈同学", Role.STUDENT),
    ("s03", "s03", "赵同学", Role.STUDENT),
]

DEMO_CLASSES = [
    # (class_id, name, teacher_id, [student_id...])
    ("cls_01", "2026 秋 · 机器学习 1 班", "t01", ["s01", "s02"]),
    ("cls_02", "2026 秋 · 机器学习 2 班", "t02", ["s03"]),
]


class Command(BaseCommand):
    help = "幂等创建演示课程、教师/学生账号、两个班级及成员关系"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--password",
            default=settings.DEMO_PASSWORD,
            help="新建账号的初始密码（默认取 DEMO_PASSWORD 设置）",
        )
        parser.add_argument(
            "--reset-passwords",
            action="store_true",
            help="同时重置已有账号密码（默认保留原密码与学习记录）",
        )

    @transaction.atomic
    def handle(self, *args, **options) -> None:
        password: str = options["password"]
        reset: bool = options["reset_passwords"]

        course, _ = Course.objects.get_or_create(
            pk="c1", defaults={"name": "机器学习"}
        )

        users: dict[str, User] = {}
        created_users = 0
        for user_id, username, display_name, role in DEMO_USERS:
            user, created = User.objects.get_or_create(
                username=username,
                defaults={
                    "id": user_id,
                    "display_name": display_name,
                    "role": role,
                    "is_active": True,
                },
            )
            if created:
                created_users += 1
                user.set_password(password)
                user.save(update_fields=["password"])
            elif reset:
                user.set_password(password)
                user.save(update_fields=["password"])
            # 角色/显示名以常量表为准，便于重复执行时纠正手工改动
            changed_fields = []
            if user.role != role:
                user.role = role
                changed_fields.append("role")
            if user.display_name != display_name:
                user.display_name = display_name
                changed_fields.append("display_name")
            if changed_fields:
                user.save(update_fields=changed_fields)
            users[user_id] = user

        created_classes = 0
        for class_id, name, teacher_id, student_ids in DEMO_CLASSES:
            classroom, created = Classroom.objects.get_or_create(
                pk=class_id,
                defaults={
                    "course": course,
                    "name": name,
                    "teacher": users[teacher_id],
                },
            )
            if created:
                created_classes += 1
            else:
                update_fields = []
                if classroom.name != name:
                    classroom.name = name
                    update_fields.append("name")
                if classroom.teacher_id != teacher_id:
                    classroom.teacher = users[teacher_id]
                    update_fields.append("teacher")
                if classroom.course_id != course.pk:
                    classroom.course = course
                    update_fields.append("course")
                if update_fields:
                    classroom.save(update_fields=update_fields)

            for student_id in student_ids:
                ClassMembership.objects.get_or_create(
                    classroom=classroom, student=users[student_id]
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"预置完成：新增账号 {created_users} 个、班级 {created_classes} 个；"
                f"当前共 {User.objects.count()} 个账号、{Classroom.objects.count()} 个班级。"
            )
        )
        if created_users and not reset:
            self.stdout.write(f"新建账号初始密码：{password}（已有账号密码保持不变）")
        self.stdout.write(
            "教师 t01 → cls_01；学生 s01/s02 → cls_01；"
            "教师 t02 → cls_02；学生 s03 → cls_02。"
        )
