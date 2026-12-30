"""双层导航壳、教师课件/题库工作台、学生答题卡/已做记录与单调建库进度条回归测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import Client

from app.core.schemas import BuildJob
from app.db import models as db_models
from app.ui.teacher import _build_progress_info
from app.worker.runner import CourseBuildWorker, InMemoryBuildJobStore


@pytest.fixture
def wb(demo_mode, db, settings):
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    call_command("seed_demo", stdout=StringIO())
    now = datetime.now(timezone.utc)

    doc1 = db_models.Document.objects.create(
        document_id="doc_wb_1",
        classroom_id="cls_01",
        course_id="c1",
        file_type="pdf",
        version=1,
        original_name="第1章_过拟合.pdf",
        stored_path="private/d1.pdf",
        file_size=2048,
        page_count=5,
        uploaded_by_id="t01",
    )
    doc2 = db_models.Document.objects.create(
        document_id="doc_wb_2",
        classroom_id="cls_01",
        course_id="c1",
        file_type="pptx",
        version=1,
        original_name="第2章_正则化.pptx",
        stored_path="private/d2.pptx",
        file_size=4096,
        page_count=8,
        uploaded_by_id="t01",
    )
    db_models.BuildJob.objects.create(
        job_id="job_wb_1",
        document=doc1,
        classroom_id="cls_01",
        course_id="c1",
        status="succeeded",
        progress_stage="succeeded",
        kp_count=1,
        active_question_count=1,
        needs_review_count=1,
    )
    db_models.BuildJob.objects.create(
        job_id="job_wb_2",
        document=doc2,
        classroom_id="cls_01",
        course_id="c1",
        status="running",
        progress_stage="authoring",
        diagnostics={"authoring_progress": {"done": 2, "total": 4}},
    )

    src1 = {"document_id": "doc_wb_1", "page": 2, "block_id": "p2-b1", "start": 0, "end": 8, "quote": "SECRET_QUOTE_DOC1", "match": "exact"}
    src2 = {"document_id": "doc_wb_2", "page": 3, "block_id": "p3-b1", "start": 0, "end": 8, "quote": "SECRET_QUOTE_DOC2", "match": "exact"}

    kp1 = db_models.KnowledgePoint.objects.create(
        kp_id="kp_wb_1", course_id="c1", classroom_id="cls_01", title="过拟合定义", summary="摘要1", sources=[src1], difficulty=0.4
    )
    kp2 = db_models.KnowledgePoint.objects.create(
        kp_id="kp_wb_2", course_id="c1", classroom_id="cls_01", title="L2正则化", summary="摘要2", sources=[src2], difficulty=0.6
    )

    def make_q(q_id: str, kp, stem: str, src: dict, status: str = "active", answer: str = "A", variant_of=None, variant_axis: str = ""):
        q = db_models.Question.objects.create(
            q_id=q_id, kp=kp, stem=stem, answer=answer, evidence=src,
            status=status, difficulty=0.5, variant_of=variant_of, variant_axis=variant_axis,
        )
        for idx, letter in enumerate("ABCD"):
            db_models.QuestionOption.objects.create(
                question=q, option_id=letter, text=f"{stem}-选项{letter}",
                why_wrong=f"SECRET_WHY_{q_id}_{letter}" if letter != answer else "", order=idx,
            )
        return q

    q1 = make_q("q_wb_1", kp1, "什么是过拟合现象", src1, status="active", answer="A")
    q1_nr = make_q("q_wb_1_nr", kp1, "待复核题目示例", src1, status="needs_review", answer="B")
    q2 = make_q("q_wb_2", kp2, "L2正则化的作用", src2, status="active", answer="C")
    q1_v = make_q("q_wb_1_v", kp1, "过拟合变式练习", src1, status="active", answer="D", variant_of=q1, variant_axis="context")

    att1 = db_models.Attempt.objects.create(
        attempt_id="att_wb_1", student_id="s01", classroom_id="cls_01", question=q1,
        answer="B", is_correct=False, latency_s=2.5, created_at=now,
    )
    db_models.Feedback.objects.create(
        feedback_id="fb_wb_1", attempt=att1, misconception="混淆欠拟合与过拟合",
        why_wrong="B描述的是欠拟合", evidence=src1, contrast="训练低验证高才是过拟合",
        hint="比较训练集和验证集误差", degraded=False,
    )
    wrong = db_models.WrongItem.objects.create(
        wrong_id="wi_wb_1", student_id="s01", classroom_id="cls_01", kp=kp1,
        state="PENDING", cycle_no=1, variant_count=0, max_variants=3,
        first_wrong_at=now, last_event_at=now,
    )
    db_models.WrongItemSource.objects.create(wrong=wrong, attempt=att1, cycle_no=1)
    db_models.VariantAssignment.objects.create(
        assignment_id="va_wb_1", wrong=wrong, cycle_no=1, question=q1_v, kind="practice"
    )
    return {
        "doc1": doc1, "doc2": doc2, "kp1": kp1, "kp2": kp2,
        "q1": q1, "q1_nr": q1_nr, "q2": q2, "q1_v": q1_v,
        "att1": att1, "wrong": wrong,
    }


def _client(user: str, *, csrf: bool = False) -> Client:
    c = Client(enforce_csrf_checks=csrf)
    c.force_login(db_models.User.objects.get(pk=user))
    return c


@pytest.mark.parametrize("path", [
    "/teacher/classes/cls_01/courseware/",
    "/student/classes/cls_01/",
    "/student/classes/cls_01/history/",
])
def test_new_routes_require_login(wb, path):
    resp = Client().get(path)
    assert resp.status_code == 302
    assert "/login/" in resp.url


@pytest.mark.parametrize("user,path", [
    ("s01", "/teacher/classes/cls_01/courseware/"),
    ("t01", "/student/classes/cls_01/"),
    ("t01", "/student/classes/cls_01/history/"),
])
def test_new_routes_enforce_role(wb, user, path):
    assert _client(user).get(path).status_code == 403


@pytest.mark.parametrize("user,path", [
    ("t02", "/teacher/classes/cls_01/courseware/"),
    ("s03", "/student/classes/cls_01/"),
    ("s03", "/student/classes/cls_01/history/"),
])
def test_new_routes_enforce_class_isolation(wb, user, path):
    assert _client(user).get(path).status_code == 404


def test_new_post_routes_enforce_csrf_and_class_isolation(wb):
    outsider = _client("t02", csrf=True)
    outsider.get("/teacher/")
    token = outsider.cookies["csrftoken"].value
    assert outsider.post(
        "/teacher/classes/cls_01/documents/doc_wb_1/deactivate/",
        HTTP_X_CSRFTOKEN=token,
    ).status_code == 404
    assert outsider.post(
        "/teacher/classes/cls_01/questions/batch-approve/",
        {"q_ids": ["q_wb_1"]},
        HTTP_X_CSRFTOKEN=token,
    ).status_code == 404
    wb["q1"].refresh_from_db()
    assert wb["q1"].status == "active"

    teacher = _client("t01", csrf=True)
    assert teacher.post("/teacher/classes/cls_01/documents/doc_wb_1/deactivate/").status_code == 403
    assert teacher.post("/teacher/classes/cls_01/questions/batch-approve/", {"q_ids": ["q_wb_1"]}).status_code == 403


def test_teacher_navigation_and_courseware_page(wb):
    teacher = _client("t01")
    resp = teacher.get("/teacher/classes/cls_01/courseware/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "第1章_过拟合.pdf" in body
    assert "第2章_正则化.pptx" in body
    assert "课件与建库" in body
    assert "题库与抽检" in body
    assert "班级报告" in body
    assert "class-switcher" in body
    assert "正在出题（2/4 个知识点）" in body
    assert "width: 73%" in body

    partial = teacher.get("/teacher/classes/cls_01/courseware/?partial=1", HTTP_HX_REQUEST="true")
    assert partial.status_code == 200
    assert "courseware-table-wrap" in partial.content.decode()
    assert "every 3s" in partial.content.decode()


def test_teacher_deactivate_document_preserves_attempts_and_revokes_assignments(wb):
    teacher = _client("t01")
    resp = teacher.post("/teacher/classes/cls_01/documents/doc_wb_1/deactivate/", follow=True)
    assert resp.status_code == 200
    wb["q1"].refresh_from_db()
    wb["q1_v"].refresh_from_db()
    wb["q1_nr"].refresh_from_db()
    wb["q2"].refresh_from_db()
    assert wb["q1"].status == "rejected"
    assert wb["q1_v"].status == "rejected"
    assert wb["q1_nr"].status == "needs_review"  # 未开放题不动
    assert wb["q2"].status == "active"  # 其他课件题目不受影响
    assert db_models.VariantAssignment.objects.get(pk="va_wb_1").revoked is True
    assert db_models.Attempt.objects.filter(pk="att_wb_1").exists()  # 历史作答完整保留
    assert db_models.QuestionReview.objects.filter(decision="rejected", question_id="q_wb_1").exists()


def test_teacher_question_filters_and_batch_approve_respects_redline(wb):
    teacher = _client("t01")
    r_doc = teacher.get("/teacher/classes/cls_01/questions/?doc=doc_wb_2")
    assert r_doc.status_code == 200
    assert "L2正则化的作用" in r_doc.content.decode()
    assert "什么是过拟合现象" not in r_doc.content.decode()

    r_var = teacher.get("/teacher/classes/cls_01/questions/?kind=variant")
    assert "过拟合变式练习" in r_var.content.decode()
    assert "L2正则化的作用" not in r_var.content.decode()

    r_kw = teacher.get("/teacher/classes/cls_01/questions/?q=待复核")
    assert "待复核题目示例" in r_kw.content.decode()
    assert "L2正则化的作用" not in r_kw.content.decode()

    # 批量通过时混入 needs_review 题目，必须严格忽略它
    resp = teacher.post(
        "/teacher/classes/cls_01/questions/batch-approve/",
        {"q_ids": ["q_wb_1", "q_wb_2", "q_wb_1_nr"], "return_query": "status=active"},
        follow=False,
    )
    assert resp.status_code == 302
    assert resp.url.endswith("/teacher/classes/cls_01/questions/?status=active")
    wb["q1_nr"].refresh_from_db()
    assert wb["q1_nr"].status == "needs_review"
    assert not db_models.QuestionReview.objects.filter(question_id="q_wb_1_nr", decision="approved").exists()
    assert db_models.QuestionReview.objects.filter(question_id="q_wb_1", decision="approved").exists()
    assert db_models.QuestionReview.objects.filter(question_id="q_wb_2", decision="approved").exists()


def test_build_progress_is_monotonic_and_no_bouncing_animation():
    now = datetime.now(timezone.utc)
    def mk(status: str, stage: str, diag: dict | None = None) -> BuildJob:
        return BuildJob(
            job_id="j1", document_id="d1", class_id="cls_01", course_id="c1",
            file_type="pdf", status=status, progress_stage=stage,
            diagnostics=diag or {}, created_at=now, updated_at=now,
        )

    sequence = [
        _build_progress_info(mk("queued", "queued"))["percent"],
        _build_progress_info(mk("running", "parsing"))["percent"],
        _build_progress_info(mk("running", "extracting"))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 0, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 2, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 4, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "committing"))["percent"],
        _build_progress_info(mk("succeeded", "succeeded"))["percent"],
    ]
    assert sequence == sorted(sequence)
    assert len(set(sequence)) == len(sequence)
    assert sequence[0] > 0 and sequence[-1] == 100

    base_html = Path("app/ui/templates/base.html").read_text(encoding="utf-8")
    app_css = Path("app/ui/static/ui/app.css").read_text(encoding="utf-8")
    assert "infinite alternate" not in base_html
    assert "infinite alternate" not in app_css
    assert ".sidebar" in app_css and ".kpi-tile" in app_css and ".q-grid" in app_css
    assert ".bento-grid" in app_css and ".hero-banner" in app_css and ".auth-wrap" in app_css and ".courseware-study-card" in app_css and ".q-review-aside" in app_css


def test_static_css_served_in_debug(settings):
    import importlib
    from django.urls import clear_url_caches
    import config.urls as root_urls

    settings.DEBUG = True
    importlib.reload(root_urls)
    clear_url_caches()
    try:
        resp = Client().get("/static/ui/app.css")
        assert resp.status_code == 200
        assert b".hero-banner" in b"".join(resp.streaming_content)
    finally:
        settings.DEBUG = False
        importlib.reload(root_urls)
        clear_url_caches()


def test_dashboard_kpi_tiles_are_clickable_and_pagination_works(wb):
    # 额外补充 25 道题验证分页（每页 20 题）与紧凑表格模式
    kp1 = wb["kp1"]
    src1 = {"document_id": "doc_wb_1", "page": 2, "block_id": "p2-b1", "start": 0, "end": 8, "quote": "SECRET_QUOTE_DOC1", "match": "exact"}
    for i in range(25):
        q = db_models.Question.objects.create(
            q_id=f"q_page_{i:02d}", kp=kp1, stem=f"分页测试题-{i:02d}", answer="A",
            evidence=src1, status="active", difficulty=0.5,
        )
        for idx, letter in enumerate("ABCD"):
            db_models.QuestionOption.objects.create(
                question=q, option_id=letter, text=f"选项{letter}", why_wrong="" if letter == "A" else "错", order=idx
            )

    teacher = _client("t01")
    td = teacher.get("/teacher/").content.decode()
    assert 'href="/teacher/classes/cls_01/courseware/"' in td
    assert 'href="/teacher/classes/cls_01/questions/?status=active"' in td
    assert 'href="/teacher/classes/cls_01/questions/?status=needs_review"' in td

    p1 = teacher.get("/teacher/classes/cls_01/questions/?page=1")
    assert p1.status_code == 200
    assert len(p1.context["questions"]) == 20
    assert p1.context["paginator"].num_pages == 2

    p2 = teacher.get("/teacher/classes/cls_01/questions/?page=2&view=table")
    assert p2.status_code == 200
    assert len(p2.context["questions"]) == 9  # 4 初始 + 25 新增 = 29
    assert "展开选项与原文依据" in p2.content.decode()

    student = _client("s01")
    sd = student.get("/student/").content.decode()
    assert 'href="/student/classes/cls_01/practice/"' in sd
    assert 'href="/student/classes/cls_01/history/"' in sd
    assert 'href="/student/classes/cls_01/wrong-items/?state=open"' in sd

    ch = student.get("/student/classes/cls_01/").content.decode()
    assert 'href="/student/classes/cls_01/wrong-items/?state=resolved"' in ch

    pr = student.get("/student/classes/cls_01/questions/q_wb_2/").content.decode()
    assert 'class="q-grid"' in pr
    assert 'id="rail-doc-filter"' in pr
    assert 'data-doc="doc_wb_2"' in pr


def test_centered_login_and_courseware_grouped_student_entries(wb):
    login_resp = Client().get("/login/")
    assert login_resp.status_code == 200
    lb = login_resp.content.decode()
    assert 'class="auth-wrap"' in lb
    assert 'class="auth-card"' in lb
    assert 'class="auth-pillars"' in lb
    assert 'class="auth-split"' not in lb

    student = _client("s01")
    for url in ("/student/", "/student/classes/cls_01/"):
        resp = student.get(url)
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "按课件开始练习" in body
        # 练习入口保留两个可区分课件，可能暗示答案的原名仅在本人已答历史展示。
        assert "课件 01" in body and "课件 02" in body
        assert "第1章_过拟合.pdf" not in body
        assert "第2章_正则化.pptx" not in body
        # 第2章有未做题 q_wb_2 -> 单一入口直达该课件首道未做题且附带 ?doc=doc_wb_2
        assert '/student/classes/cls_01/questions/q_wb_2/?doc=doc_wb_2' in body
        # 第1章原题已答完 -> 指向该课件已做记录
        assert '/student/classes/cls_01/history/?doc=doc_wb_1' in body
        # 不泄露未做题干、答案或错因
        assert "L2正则化的作用" not in body
        assert "SECRET_QUOTE_DOC2" not in body
        assert "SECRET_WHY_q_wb_2_A" not in body

    # 点击某课件入口进入做题页时，右侧课件筛选下拉自动预选该课件
    focused = student.get("/student/classes/cls_01/questions/q_wb_2/?doc=doc_wb_2")
    assert focused.status_code == 200
    fb = focused.content.decode()
    assert '<option value="doc_wb_2" selected>' in fb
    assert "SECRET_QUOTE_DOC2" not in fb


def test_student_navigation_rail_switching_and_no_leakage(wb):
    student = _client("s01")
    # 班级总览页
    overview = student.get("/student/classes/cls_01/")
    assert overview.status_code == 200
    ob = overview.content.decode()
    assert "学习总览" in ob and "做题与题单" in ob and "已做记录" in ob and "错题本" in ob and "复盘报告" in ob
    assert "class-switcher" in ob

    # 做题页包含可切换答题卡，且严禁泄露未做题答案/错因/引文
    q_resp = student.get("/student/classes/cls_01/questions/q_wb_2/")
    assert q_resp.status_code == 200
    qb = q_resp.content.decode()
    assert "应做题目清单" in qb
    assert "过拟合变式练习" not in qb  # 答题卡不暴露未做题干，仅显示编号/状态
    assert "q_wb_1_v" in qb  # 可点击切换到变式
    assert "L2正则化" in qb
    assert "SECRET_QUOTE_DOC2" not in qb
    assert "SECRET_WHY_q_wb_2_A" not in qb
    assert "跳过，做下一题" in qb


def test_student_history_shows_correct_answer_and_isolates_students(wb):
    s1 = _client("s01")
    resp = s1.get("/student/classes/cls_01/history/")
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "什么是过拟合现象" in body
    assert "正确答案" in body
    assert "A · 什么是过拟合现象-选项A" in body
    assert "混淆欠拟合与过拟合" in body
    assert "SECRET_QUOTE_DOC1" in body  # 本人已答错并生成讲解的题可回看引文
    assert "L2正则化的作用" not in body  # 未做题绝不出现在已做记录里

    # s02 不能看到 s01 的作答记录
    s2 = _client("s02")
    body2 = s2.get("/student/classes/cls_01/history/").content.decode()
    assert "什么是过拟合现象" not in body2
    assert "还没有做过题目" in body2


def test_worker_authoring_progress_callback_is_monotonic(kp):
    kp2 = kp.model_copy(update={"kp_id": "K02"})
    kp3 = kp.model_copy(update={"kp_id": "K03"})

    class DummyAuthor:
        def generate_questions_for_kp(self, item, *args, **kwargs):
            return []

    seen: list[tuple[int, int]] = []
    worker = CourseBuildWorker(store=InMemoryBuildJobStore(), llm=None, author=DummyAuthor(), max_workers=2)
    worker._generate_questions_concurrently(
        [kp, kp2, kp3], [], 1, on_progress=lambda d, t: seen.append((d, t))
    )
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]


def test_build_progress_with_extracting_progress_is_monotonic():
    now = datetime.now(timezone.utc)

    def mk(status: str, stage: str, diag: dict | None = None) -> BuildJob:
        return BuildJob(
            job_id="j_ext", document_id="d1", class_id="cls_01", course_id="c1",
            file_type="pdf", status=status, progress_stage=stage,
            diagnostics=diag or {}, created_at=now, updated_at=now,
        )

    ext_mid = _build_progress_info(
        mk("running", "extracting", {"extracting_progress": {"done": 2, "total": 4}})
    )
    assert ext_mid["stage_label"] == "正在抽取知识点（2/4 个片段）"

    sequence = [
        _build_progress_info(mk("queued", "queued"))["percent"],
        _build_progress_info(mk("running", "parsing"))["percent"],
        _build_progress_info(mk("running", "extracting", {"extracting_progress": {"done": 0, "total": 4}}))["percent"],
        ext_mid["percent"],
        _build_progress_info(mk("running", "extracting", {"extracting_progress": {"done": 4, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 0, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 2, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "authoring", {"authoring_progress": {"done": 4, "total": 4}}))["percent"],
        _build_progress_info(mk("running", "committing"))["percent"],
        _build_progress_info(mk("succeeded", "succeeded"))["percent"],
    ]
    assert sequence == sorted(sequence)
    assert len(set(sequence)) == len(sequence)
    assert 25 <= sequence[2] < sequence[3] < sequence[4] <= 52
    assert sequence[0] > 0 and sequence[-1] == 100


def test_extractor_on_progress_monotonic_and_preserves_section_order():
    import time
    from app.core.schemas import ParsedBlock, SectionChunk
    from app.core.anchors import DefaultAnchorLocator
    from app.modules.extractor import extract_knowledge_points
    from app.parsers.normalize import normalize_with_map

    chunks = []
    for i in range(1, 4):
        raw = f"第{i}章核心命题：概念{i}用于解决特定问题。"
        norm, idx_map = normalize_with_map(raw)
        blk = ParsedBlock(
            document_id="d_ext", page=i, block_id=f"p{i}-b1",
            section_path=f"第{i}章", raw_text=raw, norm_text=norm, index_map=idx_map,
        )
        chunks.append(SectionChunk(
            document_id="d_ext", section_path=f"第{i}章", pages=[i], blocks=[blk]
        ))

    class SlowFakeLLM:
        model_name = "fake"

        def generate_json(self, *, system_prompt: str, user_prompt: str, **kwargs):
            # 让第 1 个片段最慢返回，验证按原始索引保序且进度单调
            for i, delay in ((1, 0.06), (2, 0.02), (3, 0.0)):
                if f"第{i}章核心命题" in user_prompt:
                    time.sleep(delay)
                    return {
                        "items": [{
                            "title": f"概念{i}",
                            "summary": f"概念{i}说明",
                            "quote": f"概念{i}用于解决特定问题。",
                            "difficulty": 0.5,
                            "kind": "definition",
                        }]
                    }
            return {"items": []}

    locator = DefaultAnchorLocator()
    for max_workers in (1, 3):
        seen: list[tuple[int, int]] = []
        kps, metrics = extract_knowledge_points(
            chunks,
            course_id="c1",
            class_id="cls_01",
            llm=SlowFakeLLM(),
            locator=locator,
            max_workers=max_workers,
            on_progress=lambda d, t: seen.append((d, t)),
        )
        assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]
        assert [kp.title for kp in kps] == ["概念1", "概念2", "概念3"]
        assert [d["section"] for d in metrics.candidate_decisions] == [1, 2, 3]


def test_teacher_polling_views_no_store_and_dashboard_partial(wb):
    import mimetypes

    mime, _ = mimetypes.guess_type("htmx.min.js")
    assert mime in ("application/javascript", "text/javascript")

    job = db_models.BuildJob.objects.get(job_id="job_wb_1")
    job.status = "running"
    job.progress_stage = "extracting"
    job.diagnostics = {"extracting_progress": {"done": 1, "total": 4}}
    job.save(update_fields=["status", "progress_stage", "diagnostics"])

    teacher = _client("t01")

    dash = teacher.get("/teacher/")
    assert dash.status_code == 200
    assert "no-store" in dash.headers.get("Cache-Control", "")
    dash_html = dash.content.decode("utf-8")
    assert 'hx-get="/teacher/?partial=1"' in dash_html
    assert 'hx-trigger="every 3s"' in dash_html
    assert "32%" in dash_html

    dash_partial = teacher.get("/teacher/?partial=1", HTTP_HX_REQUEST="true")
    assert dash_partial.status_code == 200
    assert "no-store" in dash_partial.headers.get("Cache-Control", "")
    dash_partial_html = dash_partial.content.decode("utf-8")
    assert "<html" not in dash_partial_html.lower()
    assert 'id="dashboard-pipeline-wrap"' in dash_partial_html
    assert 'hx-trigger="every 3s"' in dash_partial_html

    cw_partial = teacher.get(
        "/teacher/classes/cls_01/courseware/?partial=1", HTTP_HX_REQUEST="true"
    )
    assert cw_partial.status_code == 200
    assert "no-store" in cw_partial.headers.get("Cache-Control", "")

    job_resp = teacher.get("/teacher/classes/cls_01/jobs/job_wb_1/")
    assert job_resp.status_code == 200
    assert "no-store" in job_resp.headers.get("Cache-Control", "")
    job_html = job_resp.content.decode("utf-8")
    assert 'href="/teacher/classes/cls_01/jobs/job_wb_1/"' in job_html
    assert "立即刷新" in job_html
    assert "正在抽取知识点（1/4 个片段）" in job_html

    db_models.BuildJob.objects.filter(job_id__in=("job_wb_1", "job_wb_2")).update(
        status="succeeded", progress_stage="succeeded"
    )

    dash_done = teacher.get("/teacher/")
    assert dash_done.status_code == 200
    assert 'hx-trigger="every 3s"' not in dash_done.content.decode("utf-8")
    dash_done_partial = teacher.get("/teacher/?partial=1", HTTP_HX_REQUEST="true")
    assert dash_done_partial.status_code == 200
    assert 'hx-trigger="every 3s"' not in dash_done_partial.content.decode("utf-8")

