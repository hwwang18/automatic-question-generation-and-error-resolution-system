"""根路由：后台 + 业务路由（登录、教师端、学生端）。"""

from __future__ import annotations

from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("app.ui.urls")),
]
