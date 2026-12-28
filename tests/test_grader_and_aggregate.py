"""确定性判分、引文降级与排序公式。"""

from datetime import datetime, timezone
from types import SimpleNamespace

from app.core.aggregate import student_weakness
from app.core.anchors import DefaultAnchorLocator
from app.core.llm import MockLLM
from app.modules.grader import DefaultGraderService


def test_grade_is_code_and_feedback_requires_locatable_quote(question, blocks):
    grader = DefaultGraderService()
    grade = grader.grade_attempt(attempt_id="a1", student_id="s01",
        class_id="cls_01", question=question, selected_option="C", latency_s=2)
    assert not grade.attempt.is_correct and grade.correct_answer == "A"
    valid = MockLLM(responses={"A3": {
        "misconception": "只看训练集表现", "why_wrong": "忽略验证集误差",
        "evidence": blocks[0].raw_text, "contrast": "应同时看训练与验证表现",
        "hint": "比较两个数据集的误差",
    }})
    feedback = grader.generate_feedback(attempt=grade.attempt, question=question,
        source_blocks=blocks, llm=valid, locator=DefaultAnchorLocator())
    assert feedback.evidence.is_student_ready and not feedback.degraded
    invalid = MockLLM(responses={"A3": {
        "misconception":"错误认知", "why_wrong":"所选项错因",
        "evidence":"课件里不存在的引文", "contrast":"对比", "hint":"提示",
    }})
    degraded = grader.generate_feedback(attempt=grade.attempt, question=question,
        source_blocks=blocks, llm=invalid, locator=DefaultAnchorLocator())
    assert degraded.degraded and degraded.evidence is None
    assert degraded.why_wrong == degraded.contrast == ""
    assert len([c for c in invalid.calls if c["module"] == "A3"]) == 3


def test_weakness_formula_uses_counts_not_model(kp):
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    items = [SimpleNamespace(kp_id="K07", state="STUBBORN", wrong_id="w1")]
    attempts = [SimpleNamespace(kp_id="K07", is_correct=False, created_at=now),
                SimpleNamespace(kp_id="K07", is_correct=False, created_at=now)]
    model_kp = SimpleNamespace(title=kp.title,
        sources=[source.model_dump() for source in kp.sources])
    ranked = student_weakness(items, attempts, {"K07": model_kp}, now=now)
    assert ranked[0]["weakness"] == 6  # 3 stubborn + 2 recent + 0.5*2 total
    assert ranked[0]["pages"] == [5]


def test_feedback_rejects_hint_revealing_answer(question, blocks):
    grader = DefaultGraderService()
    attempt = grader.grade_attempt(attempt_id="a2", student_id="s", class_id="c", question=question, selected_option="C", latency_s=1).attempt
    llm = MockLLM(responses={"A3": {"misconception": "误解", "why_wrong": "错误", "evidence": blocks[0].raw_text, "contrast": "对照", "hint": "正确答案是A"}})
    assert grader.generate_feedback(attempt=attempt, question=question, source_blocks=blocks, llm=llm, locator=DefaultAnchorLocator()).degraded
