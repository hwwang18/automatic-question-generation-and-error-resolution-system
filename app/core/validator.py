"""题目确定性校验器（成员乙，实现 ``QuestionValidator``）。

实现《项目概述》§10 Q2–Q7 与 §6.4 的结构校验，全部为纯代码、可单测：

===========  ==================================================  ==================
规则          检查                                                失败处理
===========  ==================================================  ==================
Q2           引文可定位（exact / normalized，且锚点与块内偏移一致）  重出 / 待复核
Q3           标准答案在选项内                                     拒绝
Q4           四个选项文本互不重复                                 重出
Q5           题目归属到该 KP 的 sources（同文档同页）              重出
Q6           题干与已出题不完全重复（近似重复仅提示抽检）          重出
Q7           变式保真：kp_id 一致且证据落在 KP 的 sources 内        拒绝
S1           题干不泄露正确选项（字符重叠率阈值）                  重出
S2           三个干扰项必须写 why_wrong                            重出
S3           禁止「以上都对 / 都不对」等无效选项                    重出
LLM_check    可选模型自检（1 次，不计入确定性裁决）                 待复核
===========  ==================================================  ==================

注意：``fuzzy`` 匹配只能留在排查/待复核，不能进入学生练习，因此 Q2 直接判失败。
"""

from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Optional

from app.core.schemas import (
    KnowledgePoint,
    ParsedBlock,
    Question,
    ValidationResult,
)

# 题干与正确选项的字符重叠阈值
STEM_LEAK_THRESHOLD = 0.85
# 低于该长度的选项不参与「题干泄露」判定（短词天然高频出现）
STEM_LEAK_MIN_OPTION_LEN = 6
# 近似重复（仅提示，不判失败）
NEAR_DUPLICATE_RATIO = 0.92

FORBIDDEN_OPTION_PHRASES = (
    "以上都",
    "以上均",
    "都不对",
    "都不正确",
    "全部正确",
    "全部错误",
)

_PUNCTUATION = set(
    " \t\r\n，。！？；：、“”‘’（）()《》【】[]{}<>〈〉…—－-·,.!?;:'\"`~～"
)


def normalize(text: str) -> str:
    """归一化：NFKC、去空白与常见标点、小写（用于比较而非展示）。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    normalized = "".join(ch for ch in normalized if ch not in _PUNCTUATION)
    return normalized.lower()


def _normalize_layout(text: str) -> str:
    """只处理排版差异（NFKC + 去空白），保留标点。

    ``exact`` 锚点的块内切片必须与 quote 逐字一致，仅容忍断行/空格差异，
    不能像 ``normalize`` 那样把句末标点也忽略掉。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in normalized if not ch.isspace())


def _longest_common_substring_length(left: str, right: str) -> int:
    """最长公共子串长度（选项与题干都很短，O(n*m) 足够）。"""
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    best = 0
    for ch_left in left:
        current = [0] * (len(right) + 1)
        for index, ch_right in enumerate(right, start=1):
            if ch_left == ch_right:
                current[index] = previous[index - 1] + 1
                if current[index] > best:
                    best = current[index]
        previous = current
    return best


def _evidence_error(
    question: Question,
    source_blocks: list[ParsedBlock],
    locator,
) -> Optional[str]:
    """Q2：引文必须可定位，且锚点、块内偏移与原文一致。"""
    evidence = question.evidence
    if evidence.match not in ("exact", "normalized"):
        return f"Q2：引文匹配级别为 {evidence.match}，学生端只接受 exact/normalized"

    blocks = [block for block in source_blocks if block.document_id == evidence.document_id]
    if not blocks:
        return "Q2：source_blocks 中没有该课件版本的原文块"

    same_block = [
        block
        for block in blocks
        if block.page == evidence.page and block.block_id == evidence.block_id
    ]
    if not same_block:
        return "Q2：引文锚点指向的页/块不在原文块中"

    block = same_block[0]
    if not (0 <= evidence.start <= evidence.end <= len(block.norm_text)):
        return "Q2：引文的 start/end 超出文本块范围"

    slice_text = block.norm_text[evidence.start : evidence.end]
    if evidence.match == "exact":
        offset_ok = _normalize_layout(slice_text) == _normalize_layout(evidence.quote)
    else:
        offset_ok = normalize(slice_text) == normalize(evidence.quote)
    if not offset_ok:
        return "Q2：锚点偏移与 quote 不一致（偏移必须由代码计算）"

    anchor = locator.locate_quote(evidence.quote, blocks)
    if anchor is None:
        return "Q2：定位器未命中引文"
    if anchor.match not in ("exact", "normalized"):
        return f"Q2：定位器返回 {anchor.match}，未达到可投放级别"
    if (
        anchor.document_id != evidence.document_id
        or anchor.page != evidence.page
        or anchor.block_id != evidence.block_id
    ):
        return "Q2：定位结果与 evidence 的页/块不一致"
    return None


def _attribution_error(question: Question, kp: KnowledgePoint) -> Optional[str]:
    """Q5：题目必须归属到该 KP 的出处（同课件、同页、同可信块）。"""
    if question.kp_id != kp.kp_id:
        return f"Q5：题目 kp_id={question.kp_id} 与知识点 {kp.kp_id} 不一致"
    evidence = question.evidence
    for anchor in kp.sources:
        if (anchor.match in ("exact", "normalized") and anchor.document_id == evidence.document_id
                and anchor.page == evidence.page and anchor.block_id == evidence.block_id):
            return None
    return "Q5：evidence 不在该知识点的 sources（同一可信块）范围内"


def _variant_error(question: Question, kp: KnowledgePoint) -> Optional[str]:
    """Q7：变式必须同 KP，且证据真正落在 KP 的某个出处块上。"""
    if not question.variant_of and not question.variant_axis:
        return None
    if not question.variant_of or not question.variant_axis:
        return "Q7：变式必须同时记录 variant_of 与 variant_axis"
    if question.variant_of == question.q_id:
        return "Q7：variant_of 不能指向自身"
    evidence = question.evidence
    for anchor in kp.sources:
        if (
            anchor.match in ("exact", "normalized")
            and anchor.document_id == evidence.document_id
            and anchor.page == evidence.page
            and anchor.block_id == evidence.block_id
        ):
            return None
    return "Q7：变式 evidence 未落在该 KP 的 sources 上（保真校验失败）"


def reveals_answer(text: str, question: Question) -> bool:
    """识别显式答案声明；短选项仅在答案声明上下文中判断。"""
    text = unicodedata.normalize("NFKC", text or "")
    answer = re.escape(question.answer)
    option = next((o.text.strip() for o in question.options if o.id == question.answer), "")
    marker = rf"(?:选项\s*)?{answer}(?:\s*选项)?(?![A-Za-z])"
    value = re.escape(option) if option else r"(?!)"
    return bool(re.search(rf"(?:正确答案|标准答案|答案|正确选项|应选|选择|选)\s*(?:是|为|：|:|=)?\s*(?:{marker}|{value})(?:\b|(?=[，。！？；、\s]|$))", text, re.I)
                or re.search(rf"(?:{marker}|{value})\s*(?:是|为)\s*(?:正确答案|正确选项)", text, re.I))


def _stem_leak_error(question: Question) -> Optional[str]:
    """S1：题干不得直接包含/高度重叠正确选项，避免送分。"""
    if reveals_answer(question.stem, question):
        return "S1：题干明确透露正确答案"
    answer_option = next(
        (option for option in question.options if option.id == question.answer), None
    )
    if answer_option is None:
        return None
    option_norm = normalize(answer_option.text)
    if len(option_norm) < STEM_LEAK_MIN_OPTION_LEN:
        return None
    stem_norm = normalize(question.stem)
    if option_norm in stem_norm:
        return "S1：题干直接包含正确选项"
    overlap = _longest_common_substring_length(option_norm, stem_norm) / len(option_norm)
    if overlap >= STEM_LEAK_THRESHOLD:
        return f"S1：题干与正确选项字符重叠率 {overlap:.2f} ≥ {STEM_LEAK_THRESHOLD}"
    return None


def _option_errors(question: Question) -> list[str]:
    errors: list[str] = []
    texts = [normalize(option.text) for option in question.options]
    if len(set(texts)) != 4:
        errors.append("Q4：四个选项文本必须互不重复")

    for option in question.options:
        if option.id == question.answer:
            continue
        if not (option.why_wrong or "").strip():
            errors.append(f"S2：干扰项 {option.id} 缺少 why_wrong")
        for phrase in FORBIDDEN_OPTION_PHRASES:
            if phrase in option.text:
                errors.append(f"S3：选项 {option.id} 使用了禁止表述「{phrase}」")
                break
    return errors


def _llm_check(
    question: Question,
    kp: KnowledgePoint,
    source_blocks: list[ParsedBlock],
    llm,
) -> tuple[bool, str]:
    """可选第二层：让模型以审题员身份复核（只作提示，不替代确定性规则）。"""
    payload = {
        "kp": {"title": kp.title, "summary": kp.summary},
        "question": {
            "stem": question.stem,
            "options": [
                {"id": option.id, "text": option.text} for option in question.options
            ],
            "answer": question.answer,
            "evidence_quote": question.evidence.quote,
        },
        "source_text": "\n".join(block.raw_text for block in source_blocks),
    }
    result = llm.generate_json(
        module="A2_check",
        prompt_version="A2_check_v1",
        system_prompt=(
            "你是严谨的审题员。只判断，不修改题目。"
            "依次回答：1) 是否只有一个无争议的正确答案；"
            "2) 每个干扰项是否真的会有人选；"
            "3) 题目能否只由给定原文回答。"
            '只输出 {"pass": true/false, "defects": ["..."], "fix_hint": "..."}'
        ),
        user_prompt=json.dumps(payload, ensure_ascii=False),
        temperature=0.0,
    )
    passed = bool(result.get("pass", False))
    defects = result.get("defects") or []
    hint = result.get("fix_hint", "")
    if passed:
        return True, ""
    message = "；".join(str(item) for item in defects) or "模型自检未通过"
    return False, f"LLM_check：{message}" + (f"（建议：{hint}）" if hint else "")


class DeterministicQuestionValidator:
    """Q2–Q7 + 三项结构断言；可选 LLM 自检。"""

    def validate_question(
        self,
        question: Question,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        existing_stems: list[str],
        *,
        locator,
        enable_llm_check: bool = False,
        llm=None,
    ) -> ValidationResult:
        failed: list[str] = []
        notes: list[str] = []

        # 防御性结构检查（Pydantic 已保证，仍显式断言便于定位构造错误）
        option_ids = {option.id for option in question.options}
        structure_ok = True
        if len(question.options) != 4 or len(option_ids) != 4:
            failed.append("Q3：题目必须包含 A/B/C/D 四个互不相同的选项")
            structure_ok = False
        if question.answer not in option_ids:
            failed.append("Q3：标准答案不在选项 ID 集合内")
            structure_ok = False

        if structure_ok:
            failed.extend(_option_errors(question))

        evidence_error = _evidence_error(question, source_blocks, locator)
        if evidence_error:
            failed.append(evidence_error)

        attribution_error = _attribution_error(question, kp)
        if attribution_error:
            failed.append(attribution_error)

        variant_error = _variant_error(question, kp)
        if variant_error:
            failed.append(variant_error)

        # Q6：与已出题比较归一化题干
        stem_norm = normalize(question.stem)
        existing_norm = {normalize(stem) for stem in existing_stems if stem}
        if stem_norm and stem_norm in existing_norm:
            failed.append("Q6：题干与已出题完全重复")
        else:
            for stem in existing_norm:
                if not stem:
                    continue
                ratio = SequenceMatcher(None, stem_norm, stem).ratio()
                if ratio >= NEAR_DUPLICATE_RATIO:
                    notes.append(f"Q6：题干与已有题近似（相似度 {ratio:.2f}），建议抽检")
                    break

        leak_error = _stem_leak_error(question)
        if leak_error:
            failed.append(leak_error)

        if enable_llm_check and llm is not None:
            passed, message = _llm_check(question, kp, source_blocks, llm)
            if not passed:
                notes.append(message)

        fix_hint = "；".join(notes)
        return ValidationResult(passed=not failed, failed_rules=failed, fix_hint=fix_hint)
