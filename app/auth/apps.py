"""账号与权限服务（成员乙）。

本应用不含数据表（账号表在 ``app.db``），只提供：
- 登录 / 登出视图与路由（``app/ui/auth.py`` 调用）
- ``AuthService`` 的对象级权限实现（甲、丙的视图统一调用）
- 角色装饰器（未登录跳转 ``/login/``，角色不符 403）
"""

from __future__ import annotations

from django.apps import AppConfig


class AuthConfig(AppConfig):
    name = "app.auth"
    label = "app_auth"
    verbose_name = "账号与权限（成员乙）"
    default_auto_field = "django.db.models.BigAutoField"
