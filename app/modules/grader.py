"""A3 确定性判分及有出处约束的五段式讲解。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from app.core.ids import new_id
from app.core.llm import LLMError
from app.core.validator import reveals_answer, _evidence_error
from app.core.schemas import Attempt, Feedback, GradeResult, Question


def _evidence_candidates(raw_evidence) -> list[str]:
    """提取候选引文字符串，兼容模型偶发返回数组或分号拼接形式；最终仍由定位器严格裁决。"""
    candidates: list[str] = []

    def _add(text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    if isinstance(raw_evidence, dict):
        raw_evidence = raw_evidence.get("quote", "")

    if isinstance(raw_evidence, list):
        items = [str(x).strip() for x in raw_evidence if str(x).strip()]
        if len(items) > 1:
            _add("\n".join(items))
        for item in items:
            _add(item)
        return candidates

    if isinstance(raw_evidence, str):
        _add(raw_evidence)
        if "；" in raw_evidence or ";" in raw_evidence:
            parts = [
                p.strip()
                for p in raw_evidence.replace("；", ";").split(";")
                if p.strip()
            ]
            if len(parts) > 1:
                _add("\n".join(parts))
            for part in parts:
                if len(part) >= 4:
                    _add(part)
        return candidates

    return candidates


class DefaultGraderService:
    def grade_attempt(
        self, *, attempt_id: str, student_id: str, class_id: str,
        question: Question, selected_option: Literal["A", "B", "C", "D"],
        latency_s: float, variant_assignment_id: str | None = None,
    ) -> GradeResult:
        if not attempt_id or selected_option not in {"A", "B", "C", "D"}:
            raise ValueError("作答标识和选项必须有效")
        if latency_s < 0 or question.status != "active":
            raise ValueError("作答时间或题目状态无效")
        attempt = Attempt(
            attempt_id=attempt_id, student_id=student_id, class_id=class_id,
            q_id=question.q_id, answer=selected_option,
            is_correct=selected_option == question.answer, latency_s=latency_s,
            created_at=datetime.now(timezone.utc),
            variant_assignment_id=variant_assignment_id,
        )
        return GradeResult(attempt=attempt, correct_answer=question.answer)

    def generate_feedback(self, *, attempt: Attempt, question: Question,
                          source_blocks: list, llm, locator) -> Feedback:
        if attempt.is_correct or attempt.q_id != question.q_id:
            raise ValueError("讲解只用于本题错误作答")
        selected = next(o for o in question.options if o.id == attempt.answer)
        fallback_misconception = selected.why_wrong or "还需要区分所选说法与课件原文。"
        fallback_hint = "对照课件中的关键条件，再比较四个选项。"
        source_blocks = [b for b in source_blocks if
                         (b.document_id, b.page, b.block_id) ==
                         (question.evidence.document_id, question.evidence.page, question.evidence.block_id)]
        source = "\n".join(f"第 {b.page} 页：{b.raw_text}" for b in source_blocks)[:12000]
        prompt = (
            f"题目：{question.stem}\n选项：{json.dumps([o.model_dump() for o in question.options], ensure_ascii=False)}\n"
            f"正确答案：{question.answer}\n学生选择：{attempt.answer}\n"
            f"课件原文：\n{source}\n"
            "输出 JSON 字段 misconception、why_wrong、evidence、contrast、hint。"
            "evidence 必须是单个字符串（严禁数组，严禁使用分号拼接多句），"
            "直接逐字复制课件原文中的一条连续短句，不写页码或偏移；"
            "why_wrong 必须针对学生选中的选项；hint 不直接透露答案。"
        )
        for _ in range(3):
            try:
                raw = llm.generate_json(module="A3", prompt_version="A3_v3",
                    run_id=f"attempt_{attempt.attempt_id}",
                    system_prompt="你是课程助教。只依据给定原文解释，不评价学生本人。严格输出 JSON。",
                    user_prompt=prompt)
                raw_evidence = raw.get("evidence") or raw.get("evidence_quote") or ""
                anchor = None
                for quote in _evidence_candidates(raw_evidence):
                    cand = locator.locate_quote(quote, source_blocks)
                    if (
                        cand
                        and cand.is_student_ready
                        and not _evidence_error(
                            question.model_copy(update={"evidence": cand}),
                            source_blocks,
                            locator,
                        )
                    ):
                        anchor = cand
                        break
                if anchor is None:
                    continue
                parts = {k: str(raw.get(k) or "").strip()
                         for k in ("misconception", "why_wrong", "contrast", "hint")}
                if not all(parts.values()) or reveals_answer(parts["hint"], question):
                    continue
                return Feedback(feedback_id=new_id(), attempt_id=attempt.attempt_id,
                                evidence=anchor, **parts)
            except LLMError:
                break  # 传输层已耗尽预算或发生永久失败
            except (ValueError, TypeError, KeyError, RuntimeError):
                continue
        return Feedback(feedback_id=new_id(), attempt_id=attempt.attempt_id,
                        misconception=fallback_misconception, hint=fallback_hint,
                        degraded=True)


grader_service = DefaultGraderService()
