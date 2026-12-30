"""R7 / P2-02 P2-03: split UI modules while preserving public contracts."""
from importlib import import_module
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from django.urls import reverse


ROOT = Path(__file__).resolve().parents[1]

TEACHER_ROUTES = [
    ("teacher_create_class", [], "/teacher/classes/new/"),
    ("teacher_manage_class", ["cls_01"], "/teacher/classes/cls_01/manage/"),
    ("teacher_register", [], "/teacher/register/"),
    ("teacher_register_teacher", [], "/teacher/register/teacher/"),
    ("teacher_dashboard", [], "/teacher/"),
    ("teacher_courseware", ["cls_01"], "/teacher/classes/cls_01/courseware/"),
    ("teacher_upload_document", ["cls_01"], "/teacher/classes/cls_01/documents/"),
    ("teacher_download_document", ["cls_01", "doc_01"],
     "/teacher/classes/cls_01/documents/doc_01/"),
    ("teacher_publication", ["cls_01", "doc_01"],
     "/teacher/classes/cls_01/documents/doc_01/publication/"),
    ("teacher_deactivate_document", ["cls_01", "doc_01"],
     "/teacher/classes/cls_01/documents/doc_01/deactivate/"),
    ("teacher_job_status", ["cls_01", "job_01"],
     "/teacher/classes/cls_01/jobs/job_01/"),
    ("teacher_retry_job", ["cls_01", "job_01"],
     "/teacher/classes/cls_01/jobs/job_01/retry/"),
    ("teacher_questions", ["cls_01"], "/teacher/classes/cls_01/questions/"),
    ("teacher_batch_approve_questions", ["cls_01"],
     "/teacher/classes/cls_01/questions/batch-approve/"),
    ("teacher_review_question", ["cls_01", "q_01"],
     "/teacher/classes/cls_01/questions/q_01/review/"),
    ("teacher_class_report", ["cls_01"], "/teacher/classes/cls_01/report/"),
]

STUDENT_ROUTES = [
    ("student_invitation_accept", ["inv_01"], "/student/invitations/inv_01/accept/"),
    ("student_invitation_decline", ["inv_01"], "/student/invitations/inv_01/decline/"),
    ("student_online_status", ["cls_01", "job_01"],
     "/student/classes/cls_01/online/job_01/"),
    ("student_dashboard", [], "/student/"),
    ("student_class_home", ["cls_01"], "/student/classes/cls_01/"),
    ("student_practice", ["cls_01"], "/student/classes/cls_01/practice/"),
    ("student_rail", ["cls_01"], "/student/classes/cls_01/rail/"),
    ("student_question", ["cls_01", "q_01"],
     "/student/classes/cls_01/questions/q_01/"),
    ("student_submit", ["cls_01", "q_01"],
     "/student/classes/cls_01/questions/q_01/submit/"),
    ("student_followup", ["cls_01", "a_01"],
     "/student/classes/cls_01/attempts/a_01/followup/"),
    ("student_history", ["cls_01"], "/student/classes/cls_01/history/"),
    ("student_wrong_book", ["cls_01"], "/student/classes/cls_01/wrong-items/"),
    ("student_continue_wrong", ["cls_01", "w_01"],
     "/student/classes/cls_01/wrong-items/w_01/continue/"),
    ("student_review", ["cls_01"], "/student/classes/cls_01/review/"),
    ("student_generate_review", ["cls_01"],
     "/student/classes/cls_01/review/generate/"),
    ("student_replan_review", ["cls_01"],
     "/student/classes/cls_01/review/replan/"),
    ("student_start_review_task", ["cls_01", 1],
     "/student/classes/cls_01/review/tasks/1/start/"),
]

TEACHER_VIEW_MODULES = {
    "dashboard": ("dashboard", "dashboard"),
    "courseware": ("courseware", "courseware"),
    "publication": ("courseware", "publication"),
    "deactivate_document": ("courseware", "deactivate_document"),
    "upload_document": ("courseware", "upload_document"),
    "download_document": ("courseware", "download_document"),
    "job_status": ("jobs", "job_status"),
    "retry_job": ("jobs", "retry_job"),
    "questions": ("questions", "questions"),
    "batch_approve_questions": ("questions", "batch_approve_questions"),
    "review_question": ("questions", "review_question"),
    "class_report": ("reports", "class_report"),
}

STUDENT_VIEW_MODULES = {
    "dashboard": ("dashboard", "dashboard"),
    "class_home": ("dashboard", "class_home"),
    "accept_class_invitation": ("dashboard", "accept_class_invitation"),
    "decline_class_invitation": ("dashboard", "decline_class_invitation"),
    "practice": ("practice", "practice"),
    "question": ("practice", "question"),
    "rail_partial": ("practice", "rail_partial"),
    "submit": ("submission", "submit"),
    "followup": ("submission", "followup"),
    "online_status": ("submission", "online_status"),
    "history": ("history", "history"),
    "wrong_book": ("wrong_book", "wrong_book"),
    "continue_wrong": ("wrong_book", "continue_wrong"),
    "review": ("review", "review"),
    "generate_review": ("review", "generate_review"),
    "replan_review": ("review", "replan_review"),
    "start_review_task": ("review", "start_review_task"),
}


@pytest.mark.parametrize(("name", "args", "path"), TEACHER_ROUTES)
def test_teacher_route_names_and_paths_are_unchanged(name, args, path):
    teacher = import_module("app.ui.teacher")
    assert hasattr(teacher, "urlpatterns")
    assert reverse(name, args=args) == path


@pytest.mark.parametrize(("name", "args", "path"), STUDENT_ROUTES)
def test_student_route_names_and_paths_are_unchanged(name, args, path):
    student = import_module("app.ui.student")
    assert hasattr(student, "urlpatterns")
    assert reverse(name, args=args) == path


def test_teacher_public_imports_and_split_owners():
    teacher = import_module("app.ui.teacher")
    repo = import_module("app.repositories.teacher")
    upload = import_module("app.services.upload")
    service = import_module("app.services.teacher")
    common = import_module("app.ui.teacher_views.common")

    assert teacher.StoredDocument is repo.StoredDocument
    assert teacher.TeacherRepository is repo.TeacherRepository
    assert teacher.DjangoTeacherRepository is repo.DjangoTeacherRepository
    assert teacher.TeacherController is service.TeacherController
    assert teacher.validate_upload_file is upload.validate_upload_file
    assert teacher.save_private_upload is upload.save_private_upload
    assert teacher.UploadValidationError is upload.UploadValidationError
    assert teacher.MAX_UPLOAD_BYTES == upload.MAX_UPLOAD_BYTES
    assert teacher.is_htmx_request is common.is_htmx_request
    assert teacher._build_progress_info.__module__ == "app.services.teacher"
    assert teacher._get_controller.__module__ == "app.services.teacher"
    assert teacher._build_doc_question_index.__module__ == "app.repositories.teacher"

    for attr, (module_name, _) in TEACHER_VIEW_MODULES.items():
        module = import_module(f"app.ui.teacher_views.{module_name}")
        assert getattr(teacher, attr) is getattr(module, attr), attr


def test_student_public_imports_and_split_owners():
    student = import_module("app.ui.student")
    queries = import_module("app.queries.student")

    assert student._build_student_question_rail is queries.build_student_question_rail
    assert student._build_courseware_practice_groups is queries.build_courseware_practice_groups
    assert student._build_student_question_rail.__module__ == "app.queries.student"
    assert student._build_courseware_practice_groups.__module__ == "app.queries.student"

    for attr, (module_name, _) in STUDENT_VIEW_MODULES.items():
        module = import_module(f"app.ui.student_views.{module_name}")
        assert getattr(student, attr) is getattr(module, attr), attr

    # Existing tests monkeypatch the legacy module attribute; submission views must
    # resolve it at request time instead of keeping a second reference.
    submission = import_module("app.ui.student_views.submission")
    assert "submission_orchestrator" not in vars(submission)


@pytest.mark.parametrize("module_name", [
    "app.ui.teacher_views.common",
    "app.ui.teacher_views.dashboard",
    "app.ui.teacher_views.courseware",
    "app.ui.teacher_views.jobs",
    "app.ui.teacher_views.questions",
    "app.ui.teacher_views.reports",
    "app.ui.student_views.dashboard",
    "app.ui.student_views.practice",
    "app.ui.student_views.submission",
    "app.ui.student_views.history",
    "app.ui.student_views.wrong_book",
    "app.ui.student_views.review",
    "app.ui.context_processors",
])
def test_view_modules_delegate_orm_and_queries(module_name):
    module = import_module(module_name)
    source = inspect.getsource(module)
    assert "db." not in source, module_name
    assert ".objects" not in source, module_name
    assert "transaction.atomic" not in source, module_name
    assert "RawSQL" not in source, module_name


def test_importing_split_modules_has_no_database_queries(tmp_path):
    modules = [
        "app.repositories.teacher",
        "app.services.upload",
        "app.services.teacher",
        "app.queries.student",
        "app.queries.navigation",
        "app.ui.teacher_views.dashboard",
        "app.ui.teacher_views.courseware",
        "app.ui.teacher_views.jobs",
        "app.ui.teacher_views.questions",
        "app.ui.teacher_views.reports",
        "app.ui.student_views.dashboard",
        "app.ui.student_views.practice",
        "app.ui.student_views.submission",
        "app.ui.student_views.history",
        "app.ui.student_views.wrong_book",
        "app.ui.student_views.review",
        "app.ui.teacher",
        "app.ui.student",
        "app.ui.urls",
        "config.urls",
    ]
    code = (
        "import json, os\n"
        "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')\n"
        "os.environ['LLM_MODE'] = 'mock'\n"
        "import django\n"
        "django.setup()\n"
        "from django.db import connection\n"
        "from django.test.utils import CaptureQueriesContext\n"
        "import importlib\n"
        "modules = " + repr(modules) + "\n"
        "with CaptureQueriesContext(connection) as captured:\n"
        "    for name in modules:\n"
        "        importlib.import_module(name)\n"
        "print('R7_QUERIES=' + json.dumps([q['sql'] for q in captured.captured_queries]))\n"
    )
    env = os.environ.copy()
    env.update({
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "LLM_MODE": "mock",
        "DJANGO_DB_PATH": str(tmp_path / "import-probe.sqlite3"),
        "TRACE_DIR": str(tmp_path / "trace"),
        "COURSEWARE_ROOT": str(tmp_path / "courseware"),
        "PYTHONPATH": str(ROOT),
    })
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    line = next(
        (item for item in result.stdout.splitlines() if item.startswith("R7_QUERIES=")),
        None,
    )
    assert line is not None, result.stdout
    assert json.loads(line.split("=", 1)[1]) == []
