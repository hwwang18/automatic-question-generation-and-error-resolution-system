"""学生端薄入口：聚合查询、拆分视图与原有公开导入/URL 兼容导出。"""

from __future__ import annotations

from django.urls import path

from app.core.orchestrator import (
    CONTINUE_INTENT, open_assignments, session_count, submission_orchestrator,
)
from app.modules.resolver import ReviewConflict, review_service
from app.queries.student import (
    WRONG_STATE_LABELS as _WRONG_STATE_LABELS,
    build_courseware_practice_groups as _build_courseware_practice_groups,
    build_student_question_rail as _build_student_question_rail,
    doc_name_map as _doc_name_map,
    is_student_ready as _is_student_ready,
    resolve_doc_id as _resolve_doc_id,
)
from app.services.management import accept_invitation, decline_invitation
from app.services.publication import disabled_ids, published_questions, version
from app.services.review_plan import (
    active_plan, create_plan, source_attempt, task_status,
)
from app.ui.student_views.dashboard import (
    accept_class_invitation, class_home, dashboard, decline_class_invitation,
)
from app.ui.student_views.history import history
from app.ui.student_views.practice import practice, question, rail_partial
from app.ui.student_views.review import (
    generate_review, replan_review, review, start_review_task,
)
from app.ui.student_views.submission import (
    _job_response, _queue_followup, followup, online_status, submit,
)
from app.ui.student_views.wrong_book import continue_wrong, wrong_book

urlpatterns = [
    path("invitations/<str:invitation_id>/accept/", accept_class_invitation,
         name="student_invitation_accept"),
    path("invitations/<str:invitation_id>/decline/", decline_class_invitation,
         name="student_invitation_decline"),
    path("classes/<str:class_id>/online/<str:job_id>/", online_status, name="student_online_status"),
    path("", dashboard, name="student_dashboard"),
    path("classes/<str:class_id>/", class_home, name="student_class_home"),
    path("classes/<str:class_id>/practice/", practice, name="student_practice"),
    path("classes/<str:class_id>/rail/", rail_partial, name="student_rail"),
    path("classes/<str:class_id>/questions/<str:q_id>/", question, name="student_question"),
    path("classes/<str:class_id>/questions/<str:q_id>/submit/", submit, name="student_submit"),
    path("classes/<str:class_id>/attempts/<str:attempt_id>/followup/", followup,
         name="student_followup"),
    path("classes/<str:class_id>/history/", history, name="student_history"),
    path("classes/<str:class_id>/wrong-items/", wrong_book, name="student_wrong_book"),
    path("classes/<str:class_id>/wrong-items/<str:wrong_id>/continue/", continue_wrong,
         name="student_continue_wrong"),
    path("classes/<str:class_id>/review/", review, name="student_review"),
    path("classes/<str:class_id>/review/generate/", generate_review,
         name="student_generate_review"),
    path("classes/<str:class_id>/review/replan/", replan_review, name="student_replan_review"),
    path("classes/<str:class_id>/review/tasks/<int:task_id>/start/", start_review_task,
         name="student_start_review_task"),
]
