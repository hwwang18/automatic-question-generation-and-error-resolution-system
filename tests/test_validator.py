"""Q2–Q7 校验器单测（含题干泄露、why_wrong、禁止表述与可选 LLM 自检）。"""

from __future__ import annotations

import pytest

from app.core.schemas import Anchor, KnowledgePoint, Option, ParsedBlock, Question
from app.core.validator import DeterministicQuestionValidator
from tests.support import ScriptedLLM


@pytest.fixture
def validator() -> DeterministicQuestionValidator:
    return DeterministicQuestionValidator()


def _validate(validator, question, kp, blocks, locator, *, stems=None, llm=None):
    return validator.validate_question(
        question,
        kp,
        blocks,
        stems or [],
        locator=locator,
        enable_llm_check=llm is not None,
        llm=llm,
    )


def test_valid_question_passes(validator, question, kp, blocks, locator) -> None:
    result = _validate(validator, question, kp, blocks, locator)
    assert result.passed, result.failed_rules
    assert result.failed_rules == []


def test_q2_quote_not_locatable(validator, question, kp, blocks, locator) -> None:
    broken_evidence = question.evidence.model_copy(
        update={"quote": "这句话在课件里根本不存在", "start": 0, "end": 12}
    )
    result = _validate(
        validator, question.model_copy(update={"evidence": broken_evidence}), kp, blocks, locator
    )
    assert not result.passed
    assert any(rule.startswith("Q2") for rule in result.failed_rules)


def test_q2_offset_does_not_match_quote(validator, question, kp, blocks, locator) -> None:
    broken_evidence = question.evidence.model_copy(update={"start": 0, "end": 29})
    result = _validate(
        validator, question.model_copy(update={"evidence": broken_evidence}), kp, blocks, locator
    )
    assert any(rule.startswith("Q2") for rule in result.failed_rules)


def test_q2_fuzzy_is_rejected(validator, question, kp, blocks, locator) -> None:
    fuzzy_quote = question.evidence.quote.replace("升高", "上升")
    fuzzy_anchor = locator.locate_quote(fuzzy_quote, blocks)
    assert fuzzy_anchor is not None and fuzzy_anchor.match == "fuzzy"

    result = _validate(
        validator,
        question.model_copy(update={"evidence": fuzzy_anchor}),
        kp,
        blocks,
        locator,
    )
    assert any(rule.startswith("Q2") for rule in result.failed_rules)


def test_q3_answer_outside_options(validator, question, kp, blocks, locator) -> None:
    result = _validate(
        validator, question.model_copy(update={"answer": "E"}), kp, blocks, locator
    )
    assert any(rule.startswith("Q3") for rule in result.failed_rules)


def test_q4_duplicate_option_texts(validator, question, kp, blocks, locator) -> None:
    options = [
        Option(id="A", text="相同表述"),
        Option(id="B", text="相同表述"),
        Option(id="C", text="第三种表述"),
        Option(id="D", text="第四种表述"),
    ]
    result = _validate(
        validator, question.model_copy(update={"options": options}), kp, blocks, locator
    )
    assert any(rule.startswith("Q4") for rule in result.failed_rules)


def test_q5_evidence_on_other_page(validator, question, kp, blocks, locator) -> None:
    other_page = blocks[1]
    anchor = locator.locate_quote(other_page.raw_text, blocks)
    assert anchor is not None and anchor.page == 9
    result = _validate(
        validator, question.model_copy(update={"evidence": anchor}), kp, blocks, locator
    )
    assert any(rule.startswith("Q5") for rule in result.failed_rules)


def test_q6_duplicate_stem(validator, question, kp, blocks, locator) -> None:
    result = _validate(validator, question, kp, blocks, locator, stems=[question.stem])
    assert any(rule.startswith("Q6") for rule in result.failed_rules)


def test_q6_near_duplicate_is_only_a_note(validator, question, kp, blocks, locator) -> None:
    near = question.stem.replace("62%", "63%")
    result = _validate(validator, question, kp, blocks, locator, stems=[near])
    assert result.passed
    assert "近似" in result.fix_hint


def test_q7_variant_must_point_to_source_block(validator, question, kp, blocks, locator) -> None:
    # 同一页但不同 block：Q5、Q7 均应拦截
    fake_source = Anchor(
        document_id="doc_01",
        page=5,
        block_id="p5-b9",
        start=0,
        end=6,
        quote="模型在训练集上",
        match="exact",
    )
    kp_with_other_block = kp.model_copy(update={"sources": [fake_source], "primary": 0})
    variant = question.model_copy(
        update={"variant_of": "Q07-0", "variant_axis": "context"}
    )
    result = _validate(validator, variant, kp_with_other_block, blocks, locator)
    assert any(rule.startswith("Q7") for rule in result.failed_rules)


def test_q7_variant_valid(validator, question, kp, blocks, locator) -> None:
    variant = question.model_copy(
        update={"variant_of": "Q07-0", "variant_axis": "context"}
    )
    result = _validate(validator, variant, kp, blocks, locator)
    assert result.passed, result.failed_rules


def test_s1_stem_leaks_answer(validator, question, kp, blocks, locator) -> None:
    leaky = question.model_copy(
        update={"stem": "关于过拟合，正确说法是「存在明显过拟合」，下列哪项最恰当？"}
    )
    result = _validate(validator, leaky, kp, blocks, locator)
    assert any(rule.startswith("S1") for rule in result.failed_rules)


def test_s2_distractor_missing_why_wrong(validator, question, kp, blocks, locator) -> None:
    options = [
        option.model_copy(update={"why_wrong": None})
        if option.id == "B"
        else option
        for option in question.options
    ]
    result = _validate(
        validator, question.model_copy(update={"options": options}), kp, blocks, locator
    )
    assert any(rule.startswith("S2") for rule in result.failed_rules)


def test_s3_forbidden_option_phrase(validator, question, kp, blocks, locator) -> None:
    options = [
        option.model_copy(update={"text": "以上都不对"}) if option.id == "B" else option
        for option in question.options
    ]
    result = _validate(
        validator, question.model_copy(update={"options": options}), kp, blocks, locator
    )
    assert any(rule.startswith("S3") for rule in result.failed_rules)


def test_optional_llm_self_check(validator, question, kp, blocks, locator) -> None:
    llm = ScriptedLLM(
        [{"pass": False, "defects": ["存在两个可争议答案"], "fix_hint": "重写干扰项"}]
    )
    result = _validate(validator, question, kp, blocks, locator, llm=llm)
    assert result.passed
    assert "LLM_check" in result.fix_hint
    assert llm.calls[0]["prompt_version"] == "A2_check_v1"


def test_explicit_answer_leak_and_ordinary_letter(validator, question, kp, blocks, locator):
    leaked = question.model_copy(update={"stem": "本题正确答案是A，请选择。"})
    assert any(r.startswith("S1") for r in _validate(validator, leaked, kp, blocks, locator).failed_rules)
    ordinary = question.model_copy(update={"stem": "A 公司的模型训练误差很低，验证误差很高，最可能出现什么情况？"})
    assert not any(r.startswith("S1") for r in _validate(validator, ordinary, kp, blocks, locator).failed_rules)


def test_fuzzy_source_does_not_authorize_question(validator, question, kp, blocks, locator):
    fuzzy = kp.sources[0].model_copy(update={"match": "fuzzy"})
    bad_kp = kp.model_copy(update={"sources": [fuzzy]})
    assert any(r.startswith("Q5") for r in _validate(validator, question, bad_kp, blocks, locator).failed_rules)
