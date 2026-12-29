"""A2 出题与变式生成（成员乙，实现 ``QuestionAuthor``）。

设计要点：
- **只喂原文**：Prompt 中放 KP 的 sources 对应原文块，不使用 summary 作为事实输入；
- **模型只出 quote**：``start/end`` 一律由甲的 ``AnchorLocator`` 计算，本模块不信任模型偏移；
- **有上限的重试**：出题/变式都是「首次 + 重试 2 次」，仍不过则标 ``needs_review``
  （出题）或返回 ``None``（变式，由丙的 A4 迁入 ``BLOCKED``）；
- **可追溯**：每次校验结果写 Trace，Prompt 版本固定为 ``A2_v2`` / ``A2V_v2``。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Optional

from pydantic import ValidationError

from app.core.budget import PromptBudgetExceeded, fits_request
from app.core.ids import new_id
from app.core.llm import LLMError
from app.core.schemas import (
    Anchor,
    KnowledgePoint,
    Option,
    ParsedBlock,
    Question,
    TraceRecord,
    VariantAxis,
)
from app.core.trace import NullTraceLogger, utcnow
from app.core.validator import DeterministicQuestionValidator
from app.parsers.normalize import normalize_text, normalize_with_map

A2_PROMPT_VERSION = "A2_v2"
A2_VARIANT_PROMPT_VERSION = "A2V_v2"

MAX_ROUNDS = 3  # 首次 + 重试 2 次
MAX_SOURCE_CHARS = 12000

AXIS_DESCRIPTIONS: dict[str, str] = {
    "context": "应用情境：换一个具体场景/案例，但考查的概念属性不变",
    "representation": "表征方式：在文字、表格、流程/步骤之间转换，逻辑结构不变",
    "reverse": "反向提问：由「给定条件问结论」改为「给定结论问条件/原因」",
    "distractor": "干扰项：保留正确项，换一组更有迷惑性的干扰项",
}

_A2_SYSTEM_PROMPT = (
    "你是课程助教兼命题人。你只能使用用户给出的课件原文，不得引入外部知识。"
    "你输出严格的 JSON，不要输出任何解释性文字。"
)

_A2_VARIANT_SYSTEM_PROMPT = (
    "你是课程助教兼命题人。你要基于原题生成同知识点的变式题，"
    "只能使用用户给出的课件原文，不得引入外部知识。只输出严格 JSON。"
)


def _source_text(blocks: list[ParsedBlock], kp: KnowledgePoint | None = None,
                 limit_chars=MAX_SOURCE_CHARS, *, windows=None) -> str:
    lines: list[str] = []
    remaining = limit_chars
    for block in blocks:
        header = f"[第{block.page}页/{block.block_id}] "
        if remaining <= len(header):
            break
        raw = block.raw_text
        start = 0
        limit = remaining - len(header)
        if kp and len(raw) > limit:
            anchor = next((a for a in kp.sources if a.match in ("exact", "normalized")
                           and (a.document_id, a.page, a.block_id) == (block.document_id, block.page, block.block_id)), None)
            if anchor:
                pos = raw.find(anchor.quote)
                if pos < 0 and block.index_map and anchor.start < len(block.index_map):
                    pos = block.index_map[anchor.start]
                pos = max(0, pos)
                start = max(0, min(pos - limit // 2, len(raw) - limit))
                raw = raw[start:start + limit]
        text = raw.strip()[:limit]
        if text:
            if windows is not None:
                left = start + len(raw) - len(raw.lstrip())
                windows.append((block, left, left + len(text)))
            line = header + text
            lines.append(line)
            remaining -= len(line) + 1
    return "\n".join(lines)


def _anchor_spans(kp, blocks):
    """Map trusted normalized anchor positions back to raw block intervals."""
    for block in blocks:
        norm, offsets = normalize_with_map(block.raw_text)
        for anchor in kp.sources:
            if (not anchor.is_student_ready or (anchor.document_id, anchor.page, anchor.block_id)
                    != (block.document_id, block.page, block.block_id)):
                continue
            quote = anchor.quote.strip()
            target = normalize_text(quote)
            if not target:
                continue
            start = anchor.start - block.norm_start
            end = anchor.end - block.norm_start
            if not (0 <= start < end <= len(norm) and norm[start:end] == target):
                # Legacy offsets are recoverable only for an unambiguous match.
                start = norm.find(target)
                if start < 0 or norm.find(target, start + 1) >= 0:
                    continue
                end = start + len(target)
            left, right = offsets[start], offsets[end - 1] + 1
            raw = block.raw_text[left:right]
            if raw == quote or (anchor.match == "normalized" and normalize_text(raw) == target):
                yield block, left, right


class DefaultQuestionAuthor:
    """批量出题 + 四轴变式。"""

    def __init__(
        self,
        validator: Optional[DeterministicQuestionValidator] = None,
        *,
        trace: Optional[Any] = None,
        id_factory: Callable[[], str] = new_id,
    ) -> None:
        self.validator = validator or DeterministicQuestionValidator()
        self.trace = trace or NullTraceLogger()
        self.id_factory = id_factory

    # ------------------------------------------------------------------
    # 对外协议
    # ------------------------------------------------------------------
    def generate_questions_for_kp(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        *,
        n: int = 3,
        llm,
        locator,
        run_id: Optional[str] = None,
        decisions: Optional[list[dict]] = None,
    ) -> list[Question]:
        blocks = _relevant_blocks(kp, source_blocks)

        def skip(reason):
            if decisions is not None:
                decisions.append({"kp_id": kp.kp_id, "stage": "authoring",
                                  "status": "skipped", "reason": reason})

        spans = list(_anchor_spans(kp, blocks))
        if not spans or n <= 0:
            skip("no_source")
            return []

        # Keep the original blocks for quote offsets. Only shrink the prompt window.
        low, high = 1, MAX_SOURCE_CHARS
        prompt = None
        while low <= high:
            limit = high if high == MAX_SOURCE_CHARS else (low + high) // 2
            windows = []
            source = _source_text(blocks, kp, limit, windows=windows)
            candidate = self._build_generation_prompt(kp, blocks, n, source=source)
            if fits_request(llm, _A2_SYSTEM_PROMPT, candidate, 0.8):
                if any(block is origin and left <= start and end <= right
                       for block, left, right in windows for origin, start, end in spans):
                    prompt = candidate
                low = limit + 1
            else:
                high = limit - 1
        if prompt is None:
            # A centered window can cut the end of a long quote or omit a later block.
            for block, start, end in spans:
                quote = block.raw_text[start:end]
                source = f"[第{block.page}页/{block.block_id}] {quote}"
                if len(source) > MAX_SOURCE_CHARS:
                    continue
                candidate = self._build_generation_prompt(kp, blocks, n, source=source)
                if fits_request(llm, _A2_SYSTEM_PROMPT, candidate, 0.8):
                    prompt = candidate
                    break
        if prompt is None:
            skip("prompt_budget_exceeded")
            return []

        run_id = run_id or self.trace.new_run_id("A2")
        accepted: list[Question] = []
        last_rejected: list[Question] = []
        accepted_stems: list[str] = []

        for _round in range(MAX_ROUNDS):
            try:
                data = llm.generate_json(
                    module="A2",
                    prompt_version=A2_PROMPT_VERSION,
                    system_prompt=_A2_SYSTEM_PROMPT,
                    user_prompt=prompt,
                    temperature=0.8,
                    run_id=run_id,
                )
            except PromptBudgetExceeded:
                skip("prompt_budget_exceeded")
                return accepted
            except LLMError as exc:
                self._trace_validation(
                    run_id,
                    module="A2",
                    q=None,
                    passed=False,
                    detail=f"LLMError: {exc}",
                    prompt_version=A2_PROMPT_VERSION,
                )
                break

            raw_items = data.get("questions") or data.get("items") or []
            if not isinstance(raw_items, list):
                raw_items = []

            rejected_this_round: list[Question] = []
            for index, raw in enumerate(raw_items):
                candidate_id = self._next_qid(kp.kp_id, index)
                decision = {"kp_id": kp.kp_id, "candidate_id": candidate_id,
                            "round": _round + 1, "index": index, "match": None,
                            "passed": False, "reason": "invalid_structure_or_quote"}
                if decisions is not None:
                    decisions.append(decision)
                question = self._coerce_question(
                    raw,
                    kp,
                    blocks,
                    locator,
                    q_id=candidate_id,
                )
                if question is None:
                    self._trace_validation(run_id, module="A2", q=None, passed=False,
                                           detail="Q3/结构/引文定位失败", prompt_version=A2_PROMPT_VERSION)
                    continue
                result = self.validator.validate_question(
                    question,
                    kp,
                    blocks,
                    accepted_stems,
                    locator=locator,
                )
                self._trace_validation(
                    run_id,
                    module="A2",
                    q=question,
                    passed=result.passed,
                    detail="；".join(result.failed_rules),
                    prompt_version=A2_PROMPT_VERSION,
                )
                decision.update(match=question.evidence.match, passed=result.passed,
                                reason="；".join(result.failed_rules))
                if result.passed:
                    accepted.append(question)
                    accepted_stems.append(question.stem)
                    if len(accepted) >= n:
                        break
                else:
                    rejected_this_round.append(question)
            last_rejected = rejected_this_round
            if len(accepted) >= n:
                break

        # 重试耗尽：合格题照常返回；仍不合格的候选标 needs_review 供教师抽检
        questions = accepted[:n]
        if len(questions) < n:
            for question in last_rejected:
                if len(questions) >= n:
                    break
                if question.stem in {item.stem for item in questions}:
                    continue
                questions.append(question.model_copy(update={"status": "needs_review"}))
        if not questions:
            skip("no_valid_candidate")
        return questions

    def generate_variant(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        original_question: Question,
        target_axis: VariantAxis,
        seen_stems: list[str],
        *,
        llm,
        locator,
        run_id: Optional[str] = None,
    ) -> Optional[Question]:
        blocks = _relevant_blocks(kp, source_blocks)
        if not blocks or not _source_text(blocks, kp) or target_axis not in AXIS_DESCRIPTIONS:
            return None

        run_id = run_id or self.trace.new_run_id("A2V")

        seen = [stem for stem in seen_stems[-20:] if stem]
        while True:
            prompt = self._build_variant_prompt(kp, blocks, original_question, target_axis, seen)
            if fits_request(llm, _A2_VARIANT_SYSTEM_PROMPT, prompt, 0.7):
                break
            if not seen:
                raise ValueError("原题和证据超过变式生成的上下文预算")
            seen.pop(0)

        for _round in range(MAX_ROUNDS):
            try:
                data = llm.generate_json(
                    module="A2",
                    prompt_version=A2_VARIANT_PROMPT_VERSION,
                    system_prompt=_A2_VARIANT_SYSTEM_PROMPT,
                    user_prompt=prompt,
                    temperature=0.7,
                    run_id=run_id,
                )
            except LLMError as exc:
                self._trace_validation(
                    run_id,
                    module="A2V",
                    q=None,
                    passed=False,
                    detail=f"LLMError: {exc}",
                    prompt_version=A2_VARIANT_PROMPT_VERSION,
                )
                break

            raw = data.get("question") if isinstance(data.get("question"), dict) else data
            question = self._coerce_question(
                raw,
                kp,
                blocks,
                locator,
                q_id=f"{original_question.q_id[:50]}-v{self.id_factory()[:12]}",
                variant_of=original_question.q_id,
                axis=target_axis,
            )
            if question is None:
                self._trace_validation(
                    run_id,
                    module="A2V",
                    q=None,
                    passed=False,
                    detail="模型输出无法构成合法题目（结构/引文定位失败）",
                    prompt_version=A2_VARIANT_PROMPT_VERSION,
                )
                continue

            result = self.validator.validate_question(
                question,
                kp,
                blocks,
                [*seen, original_question.stem],
                locator=locator,
            )
            self._trace_validation(
                run_id,
                module="A2V",
                q=question,
                passed=result.passed,
                detail="；".join(result.failed_rules),
                prompt_version=A2_VARIANT_PROMPT_VERSION,
            )
            if result.passed:
                return question

        return None

    # ------------------------------------------------------------------
    # Prompt 构造
    # ------------------------------------------------------------------
    def _build_generation_prompt(
        self, kp: KnowledgePoint, blocks: list[ParsedBlock], n: int, *, source=None
    ) -> str:
        return (
            f"目标知识点：{kp.title}\n"
            f"难度：{kp.difficulty}\n\n"
            "只能使用下面的原文，不得引入外部知识：\n"
            f'"""\n{source if source is not None else _source_text(blocks, kp)}\n"""\n\n'
            f"生成 {n} 道四选一单选题，要求：\n"
            "1. 4 个互不重复的选项，1 个正确、3 个干扰；每个干扰项写 why_wrong（学生为什么会这样想）。\n"
            "2. 必须给出 evidence_quote，逐字出现在上面原文中；只输出 quote，不要输出 start/end。\n"
            "3. 禁止「以上都对/都不对」，禁止双重否定。\n"
            "4. 题干可以改写原文，但不得整句照抄，也不得直接包含正确选项原句。\n"
            "5. 正确答案不得在长度、措辞详细度上系统性地区别于干扰项。\n"
            '输出 JSON：{"questions":[{"stem":"...","options":[{"id":"A","text":"...","why_wrong":null},'
            '{"id":"B","text":"...","why_wrong":"..."},{"id":"C","text":"...","why_wrong":"..."},'
            '{"id":"D","text":"...","why_wrong":"..."}],"answer":"A","evidence_quote":"...","difficulty":0.5}]}'
        )

    def _build_variant_prompt(
        self,
        kp: KnowledgePoint,
        blocks: list[ParsedBlock],
        original: Question,
        axis: str,
        seen_stems: list[str],
    ) -> str:
        original_payload = {
            "q_id": original.q_id,
            "stem": original.stem,
            "options": [
                {"id": option.id, "text": option.text, "why_wrong": option.why_wrong}
                for option in original.options
            ],
            "answer": original.answer,
            "evidence_quote": original.evidence.quote,
        }
        return (
            f"目标知识点：{kp.title}\n\n"
            f"原题：{json.dumps(original_payload, ensure_ascii=False)}\n\n"
            f"只能使用下面的原文：\n\"\"\"\n{_source_text(blocks, kp)}\n\"\"\"\n\n"
            f"变式轴：{axis}（{AXIS_DESCRIPTIONS[axis]}）。\n"
            "要求：\n"
            "1. 必须考同一个知识点，使用同一条 evidence 或同一可信出处块原文；概念不能改变。\n"
            "2. 只改变式轴对应的表面特征，不得与已出变式重复。\n"
            f"3. 不得与以下题干重复：{json.dumps(seen_stems[-20:], ensure_ascii=False)}\n"
            "4. 仍是四选一单选题，3 个干扰项写 why_wrong，禁止「以上都对/都不对」。\n"
            '输出 JSON：{"question":{"stem":"...","options":[...],"answer":"A",'
            '"evidence_quote":"...","difficulty":0.5},"variant_of":"'
            f'{original.q_id}","variant_axis":"{axis}"}}'
        )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _next_qid(self, kp_id: str, index: int) -> str:
        return f"{kp_id}-{self.id_factory()[:8]}-{index + 1}"

    def _coerce_question(
        self,
        raw: Any,
        kp: KnowledgePoint,
        blocks: list[ParsedBlock],
        locator,
        *,
        q_id: str,
        variant_of: Optional[str] = None,
        axis: Optional[VariantAxis] = None,
    ) -> Optional[Question]:
        """把模型 JSON 转成 ``Question``；引文偏移一律由定位器计算。"""
        if not isinstance(raw, dict):
            return None

        stem = str(raw.get("stem") or "").strip()
        if not stem:
            return None

        options = self._coerce_options(raw.get("options"))
        if options is None:
            return None

        raw_answer = raw.get("answer")
        if not isinstance(raw_answer, str) or raw_answer.strip().upper() not in {"A", "B", "C", "D"}:
            return None
        answer = raw_answer.strip().upper()
        quote = self._extract_quote(raw)
        if not quote:
            return None

        anchor = locator.locate_quote(quote, blocks)
        if anchor is None or anchor.match not in ("exact", "normalized"):
            return None
        if not isinstance(anchor, Anchor):  # 防御：定位器必须返回契约对象
            return None

        try:
            difficulty = float(raw.get("difficulty", kp.difficulty))
        except (TypeError, ValueError):
            difficulty = kp.difficulty
        difficulty = min(1.0, max(0.0, difficulty))

        try:
            return Question(
                q_id=q_id,
                kp_id=kp.kp_id,
                stem=stem,
                options=options,
                answer=answer,
                evidence=anchor,
                variant_of=variant_of,
                variant_axis=axis,
                difficulty=difficulty,
                status="active",
            )
        except ValidationError:
            return None

    @staticmethod
    def _coerce_options(raw_options: Any) -> Optional[list[Option]]:
        if not isinstance(raw_options, list) or len(raw_options) != 4:
            return None
        options: list[Option] = []
        for index, item in enumerate(raw_options):
            if not isinstance(item, dict):
                return None
            option_id = str(item.get("id") or item.get("option_id") or "ABCD"[index]).strip().upper()
            text = str(item.get("text") or "").strip()
            if option_id not in {"A", "B", "C", "D"} or not text:
                return None
            why_wrong = item.get("why_wrong")
            why_text = str(why_wrong).strip() if why_wrong is not None else ""
            options.append(
                Option(id=option_id, text=text, why_wrong=why_text or None)
            )
        if len({option.id for option in options}) != 4:
            return None
        return options

    @staticmethod
    def _extract_quote(raw: dict) -> str:
        quote = raw.get("evidence_quote")
        if not quote:
            evidence = raw.get("evidence")
            if isinstance(evidence, dict):
                quote = evidence.get("quote")
            elif isinstance(evidence, str):
                quote = evidence
        return str(quote or "").strip()

    def _trace_validation(
        self,
        run_id: str,
        *,
        module: str,
        q: Optional[Question],
        passed: bool,
        detail: str,
        prompt_version: str,
    ) -> None:
        raw_key = f"{module}|{q.stem if q else ''}|{detail}"
        self.trace.log(
            TraceRecord(
                run_id=run_id,
                step=self.trace.next_step(run_id),
                module=f"validate:{module}",
                input_hash=hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
                prompt_version=prompt_version,
                output={
                    "q_id": q.q_id if q else "",
                    "kp_id": q.kp_id if q else "",
                    "passed": passed,
                    "failed_rules": detail.split("；") if detail else [],
                },
                validation="ok" if passed else "failed",
                latency_ms=0.0,
                tokens=0,
                cost=0.0,
                created_at=utcnow(),
            )
        )


def _relevant_blocks(
    kp: KnowledgePoint, source_blocks: list[ParsedBlock]
) -> list[ParsedBlock]:
    """仅使用可信来源对应的块，并将长块按锚点附近分窗。"""
    selected = []
    for anchor in kp.sources:
        if anchor.match not in ("exact", "normalized"):
            continue
        for block in source_blocks:
            if (block.document_id, block.page, block.block_id) != (anchor.document_id, anchor.page, anchor.block_id):
                continue
            if block not in selected:
                selected.append(block)
    return selected
