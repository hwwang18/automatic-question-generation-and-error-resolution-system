"""实机验证发现的 5 项缺陷回归测试（A3 引文数组/分号容错、安全 Markdown/表格渲染、长哈希截断、备注回显）。"""

from __future__ import annotations

from datetime import datetime, timezone
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import Client

from app.core.anchors import DefaultAnchorLocator
from app.core.schemas import Anchor, Attempt, Option, ParsedBlock, Question
from app.db import models as db
from app.db.templatetags.md_render import render_markdown, render_stem, short_id
from app.modules.grader import DefaultGraderService
from app.modules.resolver import DefaultReviewAndReportService
from tests.support import ScriptedLLM


def _asm_fixture():
    raw = "MOV AX, DATA\nMOV DS, AX\nMOV AX, FIRST\nADD AX, SECOND"
    block = ParsedBlock(
        document_id="doc_asm",
        page=5,
        block_id="p5-b1",
        section_path="顺序结构",
        raw_text=raw,
        norm_text=raw,
        index_map=list(range(len(raw))),
    )
    anchor = Anchor(
        document_id="doc_asm",
        page=5,
        block_id="p5-b1",
        start=13,
        end=37,
        quote="MOV DS, AX\nMOV AX, FIRST",
        match="exact",
    )
    question = Question(
        q_id="Q-ASM-1",
        kp_id="K-ASM",
        stem="装入 DS 后紧接着执行的指令是？",
        options=[
            Option(id="A", text="MOV AX, FIRST", why_wrong=None),
            Option(id="B", text="MOV AX, SECOND", why_wrong="忽略了先取 FIRST"),
            Option(id="C", text="ADD AX, SECOND", why_wrong="跳过了取 FIRST"),
            Option(id="D", text="MOV THIRD1, AX", why_wrong="提前了存放指令"),
        ],
        answer="A",
        evidence=anchor,
        difficulty=0.5,
    )
    attempt = Attempt(
        attempt_id="att-asm-1",
        student_id="s01",
        class_id="cls_01",
        q_id="Q-ASM-1",
        answer="B",
        is_correct=False,
        latency_s=3.0,
        created_at=datetime.now(timezone.utc),
    )
    return question, attempt, [block]


def test_a3_feedback_accepts_array_and_semicolon_evidence_when_grounded() -> None:
    grader = DefaultGraderService()
    locator = DefaultAnchorLocator()
    question, attempt, blocks = _asm_fixture()

    array_resp = {
        "misconception": "把 SECOND 当作第一个取出的数据。",
        "why_wrong": "你选了 B，原文在取 SECOND 前先执行 MOV AX, FIRST。",
        "evidence": ["MOV DS, AX", "MOV AX, FIRST", "ADD AX, SECOND"],
        "contrast": "先取 FIRST 再做加法，不是先取 SECOND。",
        "hint": "沿装入 DS 后的下一行核对。",
    }
    fb1 = grader.generate_feedback(
        attempt=attempt,
        question=question,
        source_blocks=blocks,
        llm=ScriptedLLM([array_resp]),
        locator=locator,
    )
    assert not fb1.degraded
    assert fb1.evidence is not None and fb1.evidence.is_student_ready

    semi_resp = dict(array_resp, evidence="MOV DS, AX；MOV AX, FIRST；ADD AX, SECOND")
    fb2 = grader.generate_feedback(
        attempt=attempt,
        question=question,
        source_blocks=blocks,
        llm=ScriptedLLM([semi_resp]),
        locator=locator,
    )
    assert not fb2.degraded
    assert fb2.evidence is not None and fb2.evidence.is_student_ready


def test_a3_feedback_still_degrades_for_fabricated_array_evidence() -> None:
    grader = DefaultGraderService()
    locator = DefaultAnchorLocator()
    question, attempt, blocks = _asm_fixture()

    fake = {
        "misconception": "错因",
        "why_wrong": "分析",
        "evidence": ["原文不存在的句子一", "原文不存在的句子二"],
        "contrast": "对比",
        "hint": "提示",
    }
    fb = grader.generate_feedback(
        attempt=attempt,
        question=question,
        source_blocks=blocks,
        llm=ScriptedLLM([fake, fake, fake]),
        locator=locator,
    )
    assert fb.degraded
    assert fb.evidence is None


def test_md_render_and_inline_table_escape_xss() -> None:
    md = "## 本次复盘\n\n### 1. 概览\n- 项目 <script>alert(1)</script>\n\n| 列1 | 列2 |\n| --- | --- |\n| 值1 | <b>x</b> |"
    rendered = render_markdown(md)
    assert "<h3>本次复盘</h3>" in rendered
    assert "<h4>1. 概览</h4>" in rendered
    assert "<li>项目 &lt;script&gt;alert(1)&lt;/script&gt;</li>" in rendered
    assert "<script>" not in rendered
    assert '<table class="md-table">' in rendered
    assert "&lt;b&gt;x&lt;/b&gt;" in rendered

    inline_stem = (
        "请补全步骤②： | 步骤 | 指令 | | --- | --- | | ① | MOV AX, DATA | | ② | ______ | "
        "<script>XSS</script> 应填？"
    )
    stem_html = render_stem(inline_stem)
    assert '<table class="md-table">' in stem_html
    assert "<th>步骤</th>" in stem_html
    assert "<td>MOV AX, DATA</td>" in stem_html
    assert "&lt;script&gt;XSS&lt;/script&gt;" in stem_html
    assert "<script>XSS</script>" not in stem_html

    assert short_id("kp_" + "a" * 60, 12) == "kp_aaaaaaaaa…"
    assert short_id("K07", 12) == "K07"


@pytest.mark.django_db
def test_teacher_note_persistence_and_long_id_truncation_in_pages(demo_mode, settings) -> None:
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    call_command("seed_demo", stdout=StringIO())

    long_kp = "kp_" + "0c1a4c3b" * 7  # 59 字符
    long_q = "q_" + "1d67baa4" * 7    # 58 字符
    anchor = {
        "document_id": "doc_1",
        "page": 5,
        "block_id": "p5-b1",
        "start": 0,
        "end": 10,
        "quote": "MOV DS, AX",
        "match": "exact",
    }
    kp = db.KnowledgePoint.objects.create(
        kp_id=long_kp,
        course_id="c1",
        classroom_id="cls_01",
        title="数据段装入 DS 的步骤",
        summary="先送 AX 再送 DS",
        sources=[anchor],
        difficulty=0.5,
    )
    q = db.Question.objects.create(
        q_id=long_q,
        kp=kp,
        stem="先送 AX 再送 DS 的指令？",
        answer="A",
        evidence=anchor,
        difficulty=0.5,
        status="active",
    )
    for opt_id, txt, why in [
        ("A", "MOV DS, AX", ""),
        ("B", "MOV DS, DATA", "不能直接送段寄存器"),
        ("C", "ADD AX, SECOND", "无关"),
        ("D", "MOV AX, FIRST", "次序错误"),
    ]:
        db.QuestionOption.objects.create(
            question=q, option_id=opt_id, text=txt, why_wrong=why
        )

    client = Client()
    client.force_login(db.User.objects.get(pk="t01"))
    rev = client.post(
        f"/teacher/classes/cls_01/questions/{long_q}/review/",
        {"decision": "approved", "note": "引文与答案核对无误"},
        HTTP_HX_REQUEST="true",
    )
    assert rev.status_code == 200
    assert "引文与答案核对无误" in rev.content.decode("utf-8")
    assert 'hx-disabled-elt="find button[type=submit]"' in rev.content.decode("utf-8")

    # 整页刷新后仍可回显最近抽检备注
    page = client.get("/teacher/classes/cls_01/questions/")
    assert page.status_code == 200
    html = page.content.decode("utf-8")
    assert "引文与答案核对无误" in html
    assert f'title="{long_kp}"' in html

    # 班级报告用 id-chip 截断长 ID 且包含悬停完整 title
    rep_page = client.get("/teacher/classes/cls_01/report/")
    assert rep_page.status_code == 200
    rep_html = rep_page.content.decode("utf-8")
    assert 'class="id-chip"' in rep_html
    assert f'title="{long_kp}"' in rep_html

    # 学生复盘页渲染 Markdown 标题且截断超长 KP ID
    db.Attempt.objects.create(
        attempt_id="att-rev-1",
        student_id="s01",
        classroom_id="cls_01",
        question=q,
        answer="B",
        is_correct=False,
        latency_s=2.0,
        created_at=datetime.now(timezone.utc),
    )
    DefaultReviewAndReportService().build_student_review(
        student_id="s01",
        class_id="cls_01",
        llm=ScriptedLLM([{"index": 0}]),
    )
    stu = Client()
    stu.force_login(db.User.objects.get(pk="s01"))
    stu_rev = stu.get("/student/classes/cls_01/review/")
    assert stu_rev.status_code == 200
    stu_html = stu_rev.content.decode("utf-8")
    assert "<h3>本次复盘</h3>" in stu_html
    assert "<h4>1. 概览</h4>" in stu_html
    assert long_kp not in stu_html
