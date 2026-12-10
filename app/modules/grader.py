"""A3 确定性判分及有出处约束的五段式讲解。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from app.core.ids import new_id
from app.core.schemas import Attempt, Feedback, GradeResult, Question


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
        source = "\n".join(f"第 {b.page} 页：{b.raw_text}" for b in source_blocks)[:12000]
        prompt = (
            f"题目：{question.stem}\n选项：{json.dumps([o.model_dump() for o in question.options], ensure_ascii=False)}\n"
            f"正确答案：{question.answer}\n学生选择：{attempt.answer}\n"
            f"课件原文：\n{source}\n"
            "输出 JSON 字段 misconception、why_wrong、evidence、contrast、hint。"
            "evidence 只写课件原文中的逐字短句，不写页码或偏移；"
            "why_wrong 必须针对学生选中的选项；hint 不直接透露答案。"
        )
        for _ in range(3):
            try:
                raw = llm.generate_json(module="A3", prompt_version="A3_v1",
                    system_prompt="你是课程助教。只依据给定原文解释，不评价学生本人。严格输出 JSON。",
                    user_prompt=prompt)
                quote = raw.get("evidence") or raw.get("evidence_quote") or ""
                if isinstance(quote, dict):
                    quote = quote.get("quote", "")
                anchor = locator.locate_quote(str(quote).strip(), source_blocks) if quote else None
                if not anchor or not anchor.is_student_ready:
                    continue
                parts = {k: str(raw.get(k) or "").strip()
                         for k in ("misconception", "why_wrong", "contrast", "hint")}
                if not all(parts.values()):
                    continue
                return Feedback(feedback_id=new_id(), attempt_id=attempt.attempt_id,
                                evidence=anchor, **parts)
            except (ValueError, TypeError, KeyError, RuntimeError):
                continue
        return Feedback(feedback_id=new_id(), attempt_id=attempt.attempt_id,
                        misconception=fallback_misconception, hint=fallback_hint,
                        degraded=True)


grader_service = DefaultGraderService()
