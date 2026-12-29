"""教师端班级聚合报告视图。"""

from __future__ import annotations

from django.shortcuts import render
from django.views.decorators.http import require_GET

from app.auth.permissions import current_account, teacher_required
from app.services.teacher import _get_controller


@teacher_required
@require_GET
def class_report(request, class_id: str):
    account = current_account(request)
    ctx = _get_controller().get_class_report_context(account, class_id)
    return render(request, "teacher/class_report.html", ctx)
