"""A2 出题与变式单测：重试、待复核、四轴变式、Prompt 版本与 Trace。"""

from __future__ import annotations

from app.core.llm import LLMError
from app.core.trace import InMemoryTraceLogger
from app.modules.author import (
    A2_PROMPT_VERSION,
    A2_VARIANT_PROMPT_VERSION,
    DefaultQuestionAuthor,
)
from tests.support import (
    ScriptedLLM,
    generation_response,
    question_payload,
    variant_response,
)


def _author(trace=None) -> DefaultQuestionAuthor:
    return DefaultQuestionAuthor(
        trace=trace or InMemoryTraceLogger(),
        id_factory=lambda: "fixed0001",
    )


def test_generate_questions_happy_path(kp, blocks, locator) -> None:
    trace = InMemoryTraceLogger()
    author = _author(trace)
    llm = ScriptedLLM(
        [
            generation_response(
                question_payload(stem="某模型训练准确率 99%，验证准确率 62%。下列判断最恰当的是？"),
                question_payload(stem="训练误差很低但验证误差很高，最可能发生了什么？"),
            )
        ]
    )

    questions = author.generate_questions_for_kp(
        kp, blocks, n=2, llm=llm, locator=locator, run_id="run_a2"
    )

    assert len(questions) == 2
    assert all(q.status == "active" and q.kp_id == kp.kp_id for q in questions)
    assert all(q.evidence.page == 5 and q.evidence.match == "exact" for q in questions)
    assert llm.calls[0]["prompt_version"] == A2_PROMPT_VERSION
    assert llm.calls[0]["temperature"] == 0.8
    assert "模型在训练集上误差很低" in llm.calls[0]["user_prompt"]
    assert "evidence_quote" in llm.calls[0]["user_prompt"]
    assert any(record.module == "validate:A2" for record in trace.records)


def test_generate_questions_retries_after_bad_quote(kp, blocks, locator) -> None:
    author = _author()
    llm = ScriptedLLM(
        [
            generation_response(question_payload(quote="不存在的引文内容")),
            generation_response(question_payload(stem="关于过拟合，下列哪项判断最恰当？")),
        ]
    )

    questions = author.generate_questions_for_kp(kp, blocks, n=1, llm=llm, locator=locator)

    assert len(questions) == 1
    assert questions[0].status == "active"
    assert len(llm.calls) == 2


def test_generate_questions_marks_needs_review_after_two_retries(kp, blocks, locator) -> None:
    author = _author()
    bad = question_payload(stem="关于过拟合的判断题，请选择最恰当的一项？", missing_why_wrong=True)
    llm = ScriptedLLM([generation_response(bad) for _ in range(3)])

    questions = author.generate_questions_for_kp(kp, blocks, n=1, llm=llm, locator=locator)

    assert len(questions) == 1
    assert questions[0].status == "needs_review"
    assert len(llm.calls) == 3  # 首次 + 重试 2 次


def test_generate_questions_handles_llm_error(kp, blocks, locator) -> None:
    author = _author()
    llm = ScriptedLLM([LLMError("timeout")])
    assert author.generate_questions_for_kp(kp, blocks, n=1, llm=llm, locator=locator) == []


def test_generate_variant_happy_path(kp, blocks, question, locator) -> None:
    trace = InMemoryTraceLogger()
    author = _author(trace)
    payload = question_payload(
        stem="某同学用表格对比训练集与验证集表现，发现训练误差 0.02、验证误差 0.31。最合理的解释是？",
    )
    llm = ScriptedLLM(
        [variant_response(payload, original_q_id=question.q_id, axis="representation")]
    )

    variant = author.generate_variant(
        kp,
        blocks,
        question,
        "representation",
        [],
        llm=llm,
        locator=locator,
        run_id="run_v",
    )

    assert variant is not None
    assert variant.variant_of == question.q_id
    assert variant.variant_axis == "representation"
    assert variant.kp_id == kp.kp_id
    assert variant.q_id.startswith(f"{question.q_id}-v")
    assert llm.calls[0]["prompt_version"] == A2_VARIANT_PROMPT_VERSION
    assert "变式轴：representation" in llm.calls[0]["user_prompt"]
    assert any(record.module == "validate:A2V" for record in trace.records)


def test_generate_variant_rejects_duplicate_stem(kp, blocks, question, locator) -> None:
    author = _author()
    same_stem = question_payload(stem=question.stem)
    llm = ScriptedLLM(
        [variant_response(same_stem, original_q_id=question.q_id, axis="context") for _ in range(3)]
    )

    assert (
        author.generate_variant(
            kp, blocks, question, "context", [question.stem], llm=llm, locator=locator
        )
        is None
    )
    assert len(llm.calls) == 3


def test_generate_variant_returns_none_on_llm_error(kp, blocks, question, locator) -> None:
    author = _author()
    llm = ScriptedLLM([LLMError("boom")])
    assert (
        author.generate_variant(
            kp, blocks, question, "reverse", [], llm=llm, locator=locator
        )
        is None
    )


def test_generate_questions_uses_only_source_blocks(kp, blocks, locator) -> None:
    author = _author()
    llm = ScriptedLLM(
        [generation_response(question_payload(stem="关于过拟合，下列哪项最恰当？"))]
    )
    author.generate_questions_for_kp(kp, blocks, n=1, llm=llm, locator=locator)
    prompt = llm.calls[0]["user_prompt"]
    assert "[第5页/p5-b2]" in prompt
    assert "[第9页/p9-b1]" not in prompt  # 只喂 KP sources 所在页


def test_invalid_full_answers_retry_and_trace(kp, blocks, locator):
    trace = InMemoryTraceLogger()
    for value in ("A/B", "A because", 1):
        bad = question_payload()
        bad["answer"] = value
        llm = ScriptedLLM([generation_response(bad)] * 3)
        assert _author(trace).generate_questions_for_kp(kp, blocks, n=1, llm=llm, locator=locator) == []
    assert any("Q3" in str(record.output) for record in trace.records)


def test_prompt_uses_only_trusted_blocks_and_no_summary(kp, blocks, locator):
    from app.modules.author import _relevant_blocks, _source_text
    fuzzy = kp.sources[0].model_copy(update={"page": blocks[1].page, "block_id": blocks[1].block_id, "match": "fuzzy"})
    mixed = kp.model_copy(update={"sources": kp.sources + [fuzzy], "summary": "UNTRUSTED_SUMMARY"})
    selected = _relevant_blocks(mixed, blocks)
    assert blocks[1] not in selected
    assert "UNTRUSTED_SUMMARY" not in _author()._build_generation_prompt(mixed, selected, 1)
    long = selected[0].model_copy(update={"raw_text": "x" * 13000 + kp.sources[0].quote + "y" * 200})
    assert kp.sources[0].quote in _source_text([long], mixed)
