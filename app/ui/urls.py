"""总路由（共享冻结区，成员乙实现初始骨架）。

按约定采用 ``include`` 分发：

- ``/login/``、``/logout/``、``/`` —— 成员乙的账号与权限模块；
- ``/teacher/`` —— 成员甲的教师端（``app/ui/teacher.py`` 定义 ``urlpatterns`` 后自动挂载）；
- ``/student/`` —— 成员丙的学生端（``app/ui/student.py`` 定义 ``urlpatterns`` 后自动挂载）。

这样甲、丙只需在自己独占的视图文件里维护 ``urlpatterns``，无需改动本文件，
避免共享路由冲突。
"""

from __future__ import annotations

import importlib

from django.urls import include, path

from app.ui import auth as auth_views

urlpatterns = [
    path("", auth_views.home, name="home"),
    path("login/", auth_views.login_view, name="login"),
    path("logout/", auth_views.logout_view, name="logout"),
]


def _mount(prefix: str, module_path: str) -> list:
    """模块已定义 ``urlpatterns`` 时挂载；尚未实现时跳过。"""
    try:
        module = importlib.import_module(module_path)
    except ImportError:  # pragma: no cover - 成员尚未提交时
        return []
    if getattr(module, "urlpatterns", None):
        return [path(prefix, include(module_path))]
    return []


urlpatterns += _mount("teacher/", "app.ui.teacher")
urlpatterns += _mount("student/", "app.ui.student")
