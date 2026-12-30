"""账号与对象级权限校验（成员乙，实现 ``AuthService``）。

规则（《项目概述》§3.3 / 协作文档 §3 第 4 条）：

- 未登录 → 由视图装饰器跳转 ``/login/``；
- 角色不符 → ``403``（抛 Django ``PermissionDenied``）；
- 跨班、跨学生、资源不存在或不可见 → 一律 ``404``（抛 ``Http404``，不泄露资源存在性）。

甲、丙的视图统一从这里取权限判断，不要在各自视图里重写归属查询。
"""

from __future__ import annotations

from functools import wraps
from typing import Callable, Optional

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect

from app.core.schemas import Classroom, Question, Role, UserAccount
from app.db.models import ClassMembership, Classroom as ClassroomModel
from app.db.models import Question as QuestionModel
from app.db.models import User as UserModel
from app.services.publication import published_questions


class NotAuthenticated(Exception):
    """服务层遇到未登录用户（视图装饰器会提前跳转登录页）。"""


def current_account(request) -> UserAccount:
    """从请求取当前账号契约；未登录抛 ``NotAuthenticated``。"""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        raise NotAuthenticated("未登录")
    return _to_account(user)


def can_manage_teachers(user) -> bool:
    """仅启用中的 Django 管理员且具备 db.add_user 权限可创建教师。

    D2 采用 Django 自带权限，不新增管理员角色；教师日常建学生仍走
    teacher_required 与本班归属校验。超级用户通过 has_perm 自动满足。
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False) or not getattr(user, "is_staff", False):
        return False
    return bool(user.has_perm("db.add_user"))


def _to_account(user) -> UserAccount:
    if isinstance(user, UserAccount):
        return user
    if isinstance(user, UserModel):
        return user.to_schema()
    if hasattr(user, "to_schema"):
        return user.to_schema()
    raise TypeError(f"无法识别的账号类型：{type(user)!r}")


class DjangoAuthService:
    """基于 ORM 的对象级权限实现（无状态，可安全复用）。"""

    # -- 角色 ---------------------------------------------------------------
    def assert_role(self, user, required_role: Role) -> UserAccount:
        account = self._require_account(user)
        if account.role != required_role:
            raise PermissionDenied("当前角色无权访问该功能")
        return account

    # -- 班级 ---------------------------------------------------------------
    def get_authorized_class(self, user, class_id: str) -> Classroom:
        account = self._require_account(user)
        try:
            classroom = ClassroomModel.objects.select_related("course", "teacher").get(
                pk=class_id
            )
        except ClassroomModel.DoesNotExist as exc:
            raise Http404("班级不存在或无权访问") from exc

        if account.role == "teacher":
            if classroom.teacher_id != account.user_id:
                raise Http404("班级不存在或无权访问")
        else:
            is_member = ClassMembership.objects.filter(
                classroom=classroom, student_id=account.user_id
            ).exists()
            if not is_member:
                raise Http404("班级不存在或无权访问")
        return classroom.to_schema()

    # -- 题目 ---------------------------------------------------------------
    def assert_student_question_access(
        self, user, class_id: str, q_id: str
    ) -> Question:
        account = self.assert_role(user, "student")
        self.get_authorized_class(account, class_id)
        question = (
            published_questions(class_id).select_related("kp")
            .filter(pk=q_id)
            .first()
        )
        if question is None:
            raise Http404("题目不存在或无权访问")
        return question.to_schema()

    def get_teacher_question(self, user, class_id: str, q_id: str) -> Question:
        """教师抽检用：题目可处于 active/needs_review/rejected，但必须属于本班。"""
        account = self.assert_role(user, "teacher")
        self.get_authorized_class(account, class_id)
        question = (
            QuestionModel.objects.select_related("kp")
            .filter(pk=q_id, kp__classroom=class_id)
            .first()
        )
        if question is None:
            raise Http404("题目不存在或无权访问")
        return question.to_schema()

    # -- 内部 ---------------------------------------------------------------
    @staticmethod
    def _require_account(user) -> UserAccount:
        if user is None:
            raise NotAuthenticated("未登录")
        if hasattr(user, "is_authenticated") and not user.is_authenticated:
            raise NotAuthenticated("未登录")
        return _to_account(user)


auth_service = DjangoAuthService()


# ---------------------------------------------------------------------------
# 视图装饰器（未登录跳登录页，角色不符 403）
# ---------------------------------------------------------------------------


def role_required(role: Role) -> Callable:
    """限制视图仅允许指定角色访问。

    用法::

        @role_required("teacher")
        def upload(request, class_id): ...
    """

    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            user = getattr(request, "user", None)
            if user is None or not user.is_authenticated:
                return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
            if getattr(user, "role", None) != role:
                raise PermissionDenied("当前角色无权访问该功能")
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


teacher_required = role_required("teacher")
student_required = role_required("student")


def login_required_view(view: Callable) -> Callable:
    """只要求登录，不限制角色（首页按角色分流）。"""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
        return view(request, *args, **kwargs)

    return wrapper


def redirect_home(request):
    """登录后的角色首页；教师端/学生端尚未挂载时回到登录页。"""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return redirect(settings.LOGIN_URL)
    target = "/teacher/" if getattr(user, "role", None) == "teacher" else "/student/"
    return redirect(target)
