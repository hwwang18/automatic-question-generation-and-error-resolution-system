"""教师端薄入口：聚合仓储、服务与视图，保留旧公开导入与 urlpatterns。

具体实现拆分至：
- app.repositories.teacher：仓储、ORM 查询与数据读取；
- app.services.upload：上传校验与私有落盘；
- app.services.teacher：无框架控制器与进度计算；
- app.ui.teacher_views.*：HTTP 视图（认证、解析、调用与响应）。
"""

from __future__ import annotations

from django.urls import path

from app.db import models as db
from app.repositories.teacher import (
    DjangoTeacherRepository,
    StoredDocument,
    TeacherRepository,
    _build_doc_question_index,
    _job_to_schema,
    _resolve_kp_doc_id,
    _resolve_question_doc_id,
)
from app.services.teacher import (
    TeacherController,
    _BUILD_STEPS,
    _STAGE_BASE_PERCENT,
    _STAGE_LABELS,
    _build_progress_info,
    _get_controller,
)
from app.services.upload import (
    MAX_UPLOAD_BYTES,
    UploadValidationError,
    _SAFE_FILENAME_RE,
    _check_container,
    save_private_upload,
    validate_upload_file,
)
from app.ui.classrooms import create_class, manage_class
from app.ui.registration import register
from app.ui.teacher_views.common import (
    _attach_question_meta,
    _human_file_size,
    is_htmx_request,
)
from app.ui.teacher_views.courseware import (
    courseware,
    deactivate_document,
    download_document,
    publication,
    upload_document,
)
from app.ui.teacher_views.dashboard import dashboard
from app.ui.teacher_views.jobs import job_status, retry_job
from app.ui.teacher_views.questions import (
    batch_approve_questions,
    questions,
    review_question,
)
from app.ui.teacher_views.reports import class_report


urlpatterns = [
    path("classes/new/", create_class, name="teacher_create_class"),
    path("classes/<str:class_id>/manage/", manage_class, name="teacher_manage_class"),
    path("register/", register, {"role": db.Role.STUDENT}, name="teacher_register"),
    path("register/teacher/", register, {"role": db.Role.TEACHER}, name="teacher_register_teacher"),
    path("", dashboard, name="teacher_dashboard"),
    path(
        "classes/<str:class_id>/courseware/",
        courseware,
        name="teacher_courseware",
    ),
    path(
        "classes/<str:class_id>/documents/",
        upload_document,
        name="teacher_upload_document",
    ),
    path(
        "classes/<str:class_id>/documents/<str:document_id>/",
        download_document,
        name="teacher_download_document",
    ),
    path("classes/<str:class_id>/documents/<str:document_id>/publication/",
         publication, name="teacher_publication"),
    path(
        "classes/<str:class_id>/documents/<str:document_id>/deactivate/",
        deactivate_document,
        name="teacher_deactivate_document",
    ),
    path(
        "classes/<str:class_id>/jobs/<str:job_id>/",
        job_status,
        name="teacher_job_status",
    ),
    path(
        "classes/<str:class_id>/jobs/<str:job_id>/retry/",
        retry_job,
        name="teacher_retry_job",
    ),
    path(
        "classes/<str:class_id>/questions/",
        questions,
        name="teacher_questions",
    ),
    path(
        "classes/<str:class_id>/questions/batch-approve/",
        batch_approve_questions,
        name="teacher_batch_approve_questions",
    ),
    path(
        "classes/<str:class_id>/questions/<str:q_id>/review/",
        review_question,
        name="teacher_review_question",
    ),
    path(
        "classes/<str:class_id>/report/",
        class_report,
        name="teacher_class_report",
    ),
]
