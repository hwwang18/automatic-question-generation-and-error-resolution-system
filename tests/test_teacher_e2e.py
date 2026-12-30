"""浏览器端到端全链路集成测试（甲 + 乙 + 丙联合闭环）。

验证整条真实 Web 闭环：
教师登录 -> 上传 PPTX -> HTMX 查任务进度 -> 下载原件 -> 真实 Worker 建库（解析 + A1 + 乙的 A2/校验器 + ORM 原子开放）
-> 学生登录练习 -> 提交答错 -> 教师看班级聚合报告 -> 教师 HTMX 抽检退回题目（停止新投放、保留历史作答）。
"""

from __future__ import annotations

from io import BytesIO, StringIO
from pathlib import Path

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client
from pptx import Presentation

from app.core.llm import MockLLM
from app.db import models as db
from app.worker.runner import build_default_worker


def _make_pptx_bytes() -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "过拟合"
    slide.placeholders[1].text_frame.text = (
        "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。"
    )
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


@pytest.mark.django_db(transaction=True)
def test_browser_full_closed_loop_upload_build_practice_report_reject(
    demo_mode, settings, tmp_path: Path
) -> None:
    settings.COURSEWARE_ROOT = tmp_path / "courseware"
    settings.TRACE_DIR = tmp_path / "trace"

    call_command("seed_demo", stdout=StringIO())

    # 1. 权限与自动挂载校验
    anon = Client()
    resp = anon.get("/teacher/")
    assert resp.status_code == 302
    assert "/login/" in resp["Location"]

    stu_client = Client()
    assert stu_client.login(username="s01", password=settings.DEMO_PASSWORD)
    assert stu_client.get("/teacher/").status_code == 403

    t_client = Client()
    assert t_client.login(username="t01", password=settings.DEMO_PASSWORD)
    dash = t_client.get("/teacher/")
    assert dash.status_code == 200
    assert "cls_01" in dash.content.decode("utf-8")

    # 跨班访问 cls_02 一律返回 404
    assert t_client.get("/teacher/classes/cls_02/questions/").status_code == 404
    assert t_client.get("/teacher/classes/cls_02/report/").status_code == 404

    # 2. 教师上传 PPTX -> 跳转任务页 -> HTMX 轮询 & 下载原件
    upload = SimpleUploadedFile(
        "ch3_overfit.pptx",
        _make_pptx_bytes(),
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    up_resp = t_client.post("/teacher/classes/cls_01/documents/", {"file": upload})
    assert up_resp.status_code == 302
    job_url = up_resp["Location"]
    assert "/teacher/classes/cls_01/jobs/" in job_url

    job_page = t_client.get(job_url)
    assert job_page.status_code == 200
    assert "queued" in job_page.content.decode("utf-8")

    htmx_card = t_client.get(job_url, HTTP_HX_REQUEST="true")
    assert htmx_card.status_code == 200
    assert 'hx-trigger="every 2s"' in htmx_card.content.decode("utf-8")

    job_row = db.BuildJob.objects.get()
    dl = t_client.get(f"/teacher/classes/cls_01/documents/{job_row.document_id}/")
    assert dl.status_code == 200
    dl.close()

    # 3. 真实 Worker 建库（解析 -> A1 -> 乙的 A2 + DeterministicQuestionValidator -> 原子入库）
    quote = "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。"
    mock_llm = MockLLM(
        responses={
            "A1": {
                "items": [
                    {
                        "title": "过拟合",
                        "summary": "训练误差低、验证误差高。",
                        "quote": quote,
                        "difficulty": 0.5,
                        "kind": "definition",
                    }
                ]
            },
            "A2": {
                "questions": [
                    {
                        "stem": "某分类器在训练集表现极佳但在验证集误差陡增，该现象属于？",
                        "options": [
                            {"id": "A", "text": "过拟合", "why_wrong": None},
                            {"id": "B", "text": "欠拟合", "why_wrong": "与训练误差很低矛盾"},
                            {"id": "C", "text": "特征归一化", "why_wrong": "属于预处理方法"},
                            {"id": "D", "text": "交叉验证", "why_wrong": "属于评估方法"},
                        ],
                        "answer": "A",
                        "evidence_quote": quote,
                        "difficulty": 0.5,
                    }
                ]
            },
        }
    )
    worker = build_default_worker(llm=mock_llm, max_workers=1)
    assert worker.run_once() is True

    job_row.refresh_from_db()
    assert job_row.status == "succeeded"
    assert job_row.kp_count == 1
    assert job_row.active_question_count == 1

    # 终态后 HTMX 卡片不再包含轮询属性
    done_card = t_client.get(job_url, HTTP_HX_REQUEST="true")
    assert done_card.status_code == 200
    assert "succeeded" in done_card.content.decode("utf-8")
    assert "every 2s" not in done_card.content.decode("utf-8")

    # 教师抽检列表能看到该题
    q_list = t_client.get("/teacher/classes/cls_01/questions/")
    assert q_list.status_code == 200
    assert "某分类器在训练集表现极佳" in q_list.content.decode("utf-8")

    # 4. 学生浏览器进入练习 -> 拉到刚开放的题 -> 提交错误答案 -> 产生错题
    prac = stu_client.get("/student/classes/cls_01/practice/")
    assert prac.status_code == 302
    q_row = db.Question.objects.get(status="active")
    assert q_row.pk in prac["Location"]

    submit_resp = stu_client.post(
        f"/student/classes/cls_01/questions/{q_row.pk}/submit/",
        {
            "selected_option": "B",
            "attempt_id": "att_e2e_01",
            "latency_s": "5.2",
        },
        HTTP_HX_REQUEST="true",
    )
    assert submit_resp.status_code == 200
    assert db.Attempt.objects.filter(pk="att_e2e_01", is_correct=False).exists()
    assert db.WrongItem.objects.filter(student_id="s01", classroom_id="cls_01", state="PENDING").exists()

    # 5. 教师查看班级聚合报告（对接丙的 review_service.build_class_report）
    rep = t_client.get("/teacher/classes/cls_01/report/")
    assert rep.status_code == 200
    assert "过拟合" in rep.content.decode("utf-8")

    # 6. 教师 HTMX 退回题目 -> 停止新投放（学生访问变 404），但历史作答继续保留
    rev = t_client.post(
        f"/teacher/classes/cls_01/questions/{q_row.pk}/review/",
        {"decision": "rejected"},
        HTTP_HX_REQUEST="true",
    )
    assert rev.status_code == 200
    assert "rejected" in rev.content.decode("utf-8")

    q_row.refresh_from_db()
    assert q_row.status == "rejected"
    assert stu_client.get(f"/student/classes/cls_01/questions/{q_row.pk}/").status_code == 404
    assert db.Attempt.objects.filter(pk="att_e2e_01").exists()
