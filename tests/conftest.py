"""pytest 共享夹具：Mock 课件数据与真实三级定位器。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.anchors import DefaultAnchorLocator
from app.core.schemas import KnowledgePoint, ParsedBlock, Question

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "mock_course.json"


def load_mock_course() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def mock_data() -> dict:
    return load_mock_course()


@pytest.fixture
def blocks(mock_data: dict) -> list[ParsedBlock]:
    return [ParsedBlock.model_validate(item) for item in mock_data["blocks"]]


@pytest.fixture
def kp(mock_data: dict) -> KnowledgePoint:
    return KnowledgePoint.model_validate(mock_data["knowledge_points"][0])


@pytest.fixture
def question(mock_data: dict) -> Question:
    return Question.model_validate(mock_data["questions"][0])


@pytest.fixture
def locator() -> DefaultAnchorLocator:
    return DefaultAnchorLocator()


@pytest.fixture
def demo_mode(settings):
    """Only tests using the development seed may opt into DEBUG."""
    settings.DEBUG = True
