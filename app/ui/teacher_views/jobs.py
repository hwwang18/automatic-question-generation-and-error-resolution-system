"""教师端建库任务状态与重试视图。"""

from __future__ import annotations

from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from app.auth.permissions import current_account, teacher_required
from app.repositories.teacher import is_publication_disabled
from app.services.teacher import _get_controller
from app.ui.teacher_views.common import is_htmx_request


@teacher_required
@require_GET
@never_cache
def job_status(request, class_id: str, job_id: str):
    account = current_account(request)
    htmx = is_htmx_request(dict(request.headers))
    try:
        template, ctx = _get_controller().get_job_view(
            account, class_id, job_id, htmx=htmx
        )
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    ctx["publication_disabled"] = is_publication_disabled(class_id, ctx["job"].document_id)
    return render(request, template, ctx)

@teacher_required
@require_POST
def retry_job(request, class_id: str, job_id: str):
    account = current_account(request)
    try:
        _get_controller().handle_retry_job(account, class_id, job_id)
    except LookupError as exc:
        raise Http404(str(exc)) from exc
    except ValueError as exc:
        return HttpResponse(str(exc), status=409)
    return redirect("teacher_job_status", class_id=class_id, job_id=job_id)
