"""契约与接口冒烟测试：验证 schemas.py、interfaces.py 及 Mock 夹具可直接运行。"""

from __future__ import annotations

import json
from pathlib import Path

from app.core import interfaces
from app.core.schemas import (
    Anchor,
    Classroom,
    KnowledgePoint,
    ParsedBlock,
    Question,
    StudentQuestionView,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "mock_course.json"


def test_mock_fixture_matches_schemas() -> None:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    classroom = Classroom.model_validate(data["classroom"])
    assert classroom.class_id == "cls_01"

    blocks = [ParsedBlock.model_validate(b) for b in data["blocks"]]
    assert len(blocks) == 2

    kps = [KnowledgePoint.model_validate(k) for k in data["knowledge_points"]]
    assert kps[0].primary_anchor.is_student_ready

    questions = [Question.model_validate(q) for q in data["questions"]]
    student_view = StudentQuestionView.from_question(questions[0])
    dumped = student_view.model_dump()
    assert "answer" not in dumped
    assert "evidence" not in dumped
    assert all("why_wrong" not in opt for opt in dumped["options"])


def test_anchor_match_level_guard() -> None:
    fuzzy_anchor = Anchor(
        document_id="doc_01",
        page=5,
        block_id="p5-b2",
        start=0,
        end=10,
        quote="训练集误差很低",
        match="fuzzy",
    )
    assert not fuzzy_anchor.is_student_ready


def test_interfaces_importable() -> None:
    required_protocols = [
        "LLMClient",
        "TraceLogger",
        "AuthService",
        "AnchorLocator",
        "DocumentParser",
        "DocumentBlockStore",
        "KnowledgeExtractor",
        "QuestionValidator",
        "QuestionAuthor",
        "GraderService",
        "WrongFSM",
        "SubmissionOrchestrator",
        "ReviewAndReportService",
    ]
    for name in required_protocols:
        assert hasattr(interfaces, name), f"Missing protocol: {name}"
