"""[成员甲] A1 知识点抽取模块（实现 KnowledgeExtractor）。

流水线：
1. 按 SectionChunk 并发调用统一 LLMClient（支持 5-8 路并发，保持结果顺序确定）；
2. 对每条候选执行三级引文定位（AnchorLocator）；
3. 引文未命中的候选按 §9.2 触发最多 1 次定向重试，仍未命中则计入 failed_quote_count；
4. 置信度由匹配级别写死（exact=1.0, normalized=0.9, fuzzy=0.6），fuzzy 标为 low_confidence；
5. 全局归并：按归一化标题与文本相似度合并重复命题，保留多页 sources 与 also_on_pages。
"""

from __future__ import annotations

import bisect

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Callable, Optional

from app.core.budget import PromptBudgetExceeded, fits_request
from app.core.interfaces import AnchorLocator, LLMClient
from app.core.schemas import (
    Anchor,
    ExtractionMetrics,
    KnowledgePoint,
    KPKind,
    SectionChunk,
)
from app.parsers.normalize import normalize_text, normalize_with_map

try:
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:  # pragma: no cover
    _rf_fuzz = None

PROMPT_VERSION = "A1_v1"
RETRY_PROMPT_VERSION = "A1_v1_retry"

_VALID_KINDS: set[str] = {"definition", "causal", "classification", "step", "contrast"}
_CONFIDENCE_BY_MATCH = {
    "exact": 1.0,
    "normalized": 0.9,
    "fuzzy": 0.6,
}


def _text_similarity(a: str, b: str) -> float:
    na, nb = normalize_text(a).lower(), normalize_text(b).lower()
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if _rf_fuzz is not None:
        return float(_rf_fuzz.ratio(na, nb)) / 100.0
    return SequenceMatcher(None, na, nb).ratio()


def _section_quota(chunk: SectionChunk) -> int:
    total_chars = sum(len(b.norm_text) for b in chunk.blocks)
    return max(1, min(8, round(total_chars / 200) or 1))


def _format_section_text(chunk: SectionChunk) -> str:
    parts: list[str] = []
    for blk in chunk.blocks:
        parts.append(f"[第{blk.page}页/{blk.block_id}] {blk.raw_text}")
    return "\n\n".join(parts)


def _build_extract_prompts(chunk: SectionChunk, course_name: str) -> tuple[str, str]:
    quota = _section_quota(chunk)
    course_label = course_name or "本课程"
    system_prompt = (
        f"你是《{course_label}》的助教。你只能使用下面给出的本节原文，严禁引入任何外部知识。\n"
        "请从本节提取可以被单独考查的知识点命题，输出严格 JSON 对象："
        '{"items":[{"title":"...","summary":"...","quote":"...","difficulty":0.5,"kind":"definition"}]}。'
    )
    user_prompt = (
        f"【章节】{chunk.section_path}\n"
        f"【建议数量】按内容密度提取 0-{quota} 条（上限 8 条）。目录、致谢、纯图页返回空数组。\n"
        "【要求】\n"
        "1. 每个命题必须附带一条逐字出现在原文中的 quote（同一句或同一段内的完整命题，8-10 字短定义允许）；\n"
        "2. kind 仅限 definition / causal / classification / step / contrast；\n"
        "3. difficulty 为 0.0 到 1.0 的浮点数；\n"
        "4. 不要把章节标题本身当成知识点，不得编造原文未出现的内容。\n\n"
        f"【本节原文】\n\"\"\"\n{_format_section_text(chunk)}\n\"\"\""
    )
    return system_prompt, user_prompt


def _build_retry_prompts(
    chunk: SectionChunk,
    missed_items: list[dict[str, Any]],
    course_name: str,
) -> tuple[str, str]:
    course_label = course_name or "本课程"
    missed_desc = "\n".join(
        f"- 标题：{it.get('title', '')}（原引文未命中：{it.get('quote', '')}）"
        for it in missed_items
    )
    system_prompt = (
        f"你是《{course_label}》的助教。你只能逐字摘录给定原文，严禁改写引文或引入外部知识。\n"
        '输出严格 JSON 对象：{"items":[{"title":"...","summary":"...","quote":"...","difficulty":0.5,"kind":"definition"}]}。'
    )
    user_prompt = (
        f"【章节】{chunk.section_path}\n"
        "以下知识点的 quote 在原文中未能定位，请从下方原文中重新**逐字复制**对应句子作为 quote；"
        "若原文确实不包含该命题，请直接省略。\n"
        f"{missed_desc}\n\n"
        f"【本节原文】\n\"\"\"\n{_format_section_text(chunk)}\n\"\"\""
    )
    return system_prompt, user_prompt


def _unwrap_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("items", "knowledge_points", "kps", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _parse_difficulty(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.5
    return max(0.0, min(1.0, num))


def _parse_kind(value: Any) -> Optional[KPKind]:
    if isinstance(value, str) and value in _VALID_KINDS:
        return value  # type: ignore[return-value]
    return None


@dataclass
class _GroundedCandidate:
    title: str
    summary: str
    anchor: Anchor
    difficulty: float
    kind: Optional[KPKind]


@dataclass
class _SectionOutcome:
    candidates: list[_GroundedCandidate]
    had_raw_candidates: bool = False
    failed: bool = False
    exact: int = 0
    normalized: int = 0
    fuzzy: int = 0
    failed_quotes: int = 0
    candidate_decisions: list[dict] = field(default_factory=list)


def _ground_items(
    raw_items: list[dict[str, Any]],
    chunk: SectionChunk,
    locator: AnchorLocator,
    decisions: Optional[list[dict]] = None,
    round_number: int = 1,
) -> tuple[list[_GroundedCandidate], list[dict[str, Any]]]:
    grounded: list[_GroundedCandidate] = []
    missed: list[dict[str, Any]] = []

    for candidate_index, item in enumerate(raw_items, 1):
        title = str(item.get("title", "")).strip()
        summary = str(item.get("summary", "")).strip()
        quote = str(item.get("quote", "")).strip()
        if not title or not summary:
            if decisions is not None:
                decisions.append({"blocks": [b.block_id for b in chunk.blocks], "round": round_number, "candidate_index": candidate_index, "match": None, "reason": "missing_title_or_summary"})
            continue
        anchor = locator.locate_quote(quote, chunk.blocks) if quote else None
        if anchor is not None:
            origin = next((b for b in chunk.blocks if b.block_id == anchor.block_id and b.page == anchor.page), None)
            if origin is not None:
                anchor = anchor.model_copy(update={"start": anchor.start + origin.norm_start, "end": anchor.end + origin.norm_start})
        if decisions is not None:
            decisions.append({"blocks": [anchor.block_id] if anchor else [b.block_id for b in chunk.blocks], "round": round_number, "candidate_index": candidate_index, "match": anchor.match if anchor else None, "reason": None if anchor else ("quote_not_found" if quote else "missing_quote")})
        if anchor is None:
            missed.append(item)
            continue
        grounded.append(
            _GroundedCandidate(
                title=title,
                summary=summary,
                anchor=anchor,
                difficulty=_parse_difficulty(item.get("difficulty")),
                kind=_parse_kind(item.get("kind")),
            )
        )
    return grounded, missed


def _process_single_chunk(
    chunk: SectionChunk,
    *,
    llm: LLMClient,
    locator: AnchorLocator,
    course_name: str,
    run_id: Optional[str],
) -> _SectionOutcome:
    outcome = _SectionOutcome(candidates=[])
    sys_p, user_p = _build_extract_prompts(chunk, course_name)

    try:
        resp = llm.generate_json(
            module="A1",
            prompt_version=PROMPT_VERSION,
            system_prompt=sys_p,
            user_prompt=user_p,
            temperature=0.2,
            run_id=run_id,
        )
    except PromptBudgetExceeded:
        raise
    except Exception:
        outcome.failed = True
        return outcome

    raw_items = _unwrap_items(resp)
    if not raw_items:
        return outcome

    outcome.had_raw_candidates = True
    grounded, missed = _ground_items(raw_items, chunk, locator, outcome.candidate_decisions, 1)

    # §9.2：quote 未命中时最多定向重试 1 次
    if missed:
        retry_sys, retry_user = _build_retry_prompts(chunk, missed, course_name)
        try:
            retry_resp = llm.generate_json(
                module="A1",
                prompt_version=RETRY_PROMPT_VERSION,
                system_prompt=retry_sys,
                user_prompt=retry_user,
                temperature=0.1,
                run_id=run_id,
            )
            retry_items = _unwrap_items(retry_resp)
            retry_grounded, retry_missed = _ground_items(retry_items, chunk, locator, outcome.candidate_decisions, 2)
            grounded.extend(retry_grounded)
            # 重试后仍未找回的数量计入失败引文
            still_failed = max(len(retry_missed), len(missed) - len(retry_grounded))
            outcome.failed_quotes += still_failed
        except PromptBudgetExceeded:
            raise
        except Exception:
            outcome.failed_quotes += len(missed)

    for cand in grounded:
        if cand.anchor.match == "exact":
            outcome.exact += 1
        elif cand.anchor.match == "normalized":
            outcome.normalized += 1
        else:
            outcome.fuzzy += 1

    outcome.candidates = grounded
    return outcome


def _merge_candidates_globally(
    candidates: list[_GroundedCandidate],
    *,
    course_id: str,
    class_id: str,
    dedup_threshold: float = 0.85,
) -> list[KnowledgePoint]:
    """按归一化标题与语义文本相似度去重，并保留多页 sources 与 also_on_pages。"""
    merged: list[KnowledgePoint] = []

    for cand in candidates:
        matched_kp: Optional[KnowledgePoint] = None
        for existing in merged:
            title_sim = _text_similarity(cand.title, existing.title)
            summary_sim = _text_similarity(cand.summary, existing.summary)
            if title_sim >= dedup_threshold or (title_sim >= 0.72 and summary_sim >= dedup_threshold):
                matched_kp = existing
                break

        cand_conf = _CONFIDENCE_BY_MATCH[cand.anchor.match]
        cand_status = "active" if cand.anchor.is_student_ready else "low_confidence"

        if matched_kp is None:
            kp_id = f"K{len(merged) + 1:02d}"
            merged.append(
                KnowledgePoint(
                    kp_id=kp_id,
                    course_id=course_id,
                    class_id=class_id,
                    title=cand.title,
                    summary=cand.summary,
                    sources=[cand.anchor],
                    primary=0,
                    also_on_pages=[],
                    kind=cand.kind,
                    difficulty=cand.difficulty,
                    prerequisites=[],
                    confidence=cand_conf,
                    status=cand_status,
                )
            )
        else:
            # 合并出处锚点（去重完全相同的 block + 区间）
            anchor_sig = (
                cand.anchor.document_id,
                cand.anchor.block_id,
                cand.anchor.start,
                cand.anchor.end,
            )
            existing_sigs = {
                (a.document_id, a.block_id, a.start, a.end) for a in matched_kp.sources
            }
            if anchor_sig not in existing_sigs:
                matched_kp.sources.append(cand.anchor)
                new_idx = len(matched_kp.sources) - 1
                # 若新锚点匹配质量更高，则升级为主锚点
                if cand_conf > matched_kp.confidence:
                    matched_kp.primary = new_idx
                    matched_kp.confidence = cand_conf
                    matched_kp.status = cand_status

            primary_page = matched_kp.primary_anchor.page
            also_pages = sorted(
                {a.page for a in matched_kp.sources if a.match in ("exact", "normalized") and a.page != primary_page}
            )
            matched_kp.also_on_pages = also_pages

    return merged


def _budget_chunks(chunk: SectionChunk, llm: LLMClient, course_name: str) -> list[SectionChunk]:
    """Create transient slices; original parsed blocks remain available for persistence."""
    system, user = _build_extract_prompts(chunk, course_name)
    if sum(len(b.raw_text) for b in chunk.blocks) <= 1800 and fits_request(llm, system, user, 0.2):
        return [chunk]
    result = []
    for block in chunk.blocks:
        norm, mapping = normalize_with_map(block.raw_text)
        start = 0
        while start < len(block.raw_text):
            lo, hi, best = 1, min(1800, len(block.raw_text) - start), 0
            while lo <= hi:
                size = (lo + hi) // 2
                end = start + size
                ns = bisect.bisect_left(mapping, start)
                ne = bisect.bisect_left(mapping, end)
                part = block.model_copy(update={"raw_text": block.raw_text[start:end], "norm_text": norm[ns:ne], "index_map": [x-start for x in mapping[ns:ne]], "raw_start": block.raw_start + start, "norm_start": block.norm_start + ns})
                candidate = chunk.model_copy(update={"blocks": [part], "pages": [block.page]})
                system, user = _build_extract_prompts(candidate, course_name)
                if fits_request(llm, system, user, 0.2):
                    best = size
                    lo = size + 1
                else:
                    hi = size - 1
            if not best:
                raise PromptBudgetExceeded("Prompt overhead exceeds budget")
            end = start + best
            if end < len(block.raw_text) and best >= 200:
                text = block.raw_text
                floor = start + best // 2
                for separators in ("\n\n", "\n", "\u3002\uff01\uff1f!?", "\uff1b;\uff0c,"):
                    positions = [text.rfind(ch, floor, end) for ch in separators] if separators != "\n\n" else [text.rfind(separators, floor, end)]
                    pos = max(positions)
                    if pos >= floor:
                        end = pos + (2 if separators == "\n\n" else 1)
                        break
            ns, ne = bisect.bisect_left(mapping, start), bisect.bisect_left(mapping, end)
            part = block.model_copy(update={"raw_text": block.raw_text[start:end], "norm_text": norm[ns:ne], "index_map": [x-start for x in mapping[ns:ne]], "raw_start": block.raw_start + start, "norm_start": block.norm_start + ns})
            result.append(chunk.model_copy(update={"blocks": [part], "pages": [block.page]}))
            if end == len(block.raw_text):
                break
            start = end - min(100, best // 4)
    return result



class DefaultKnowledgeExtractor:
    """实现 app.core.interfaces.KnowledgeExtractor 协议的 A1 抽取器。"""

    def __init__(
        self,
        *,
        max_workers: int = 6,
        course_name: str = "",
        dedup_threshold: float = 0.85,
        run_id: Optional[str] = None,
    ) -> None:
        self.max_workers = max_workers
        self.course_name = course_name
        self.dedup_threshold = dedup_threshold
        self.run_id = run_id

    def extract_knowledge_points(
        self,
        chunks: list[SectionChunk],
        *,
        course_id: str,
        class_id: str,
        llm: LLMClient,
        locator: AnchorLocator,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> tuple[list[KnowledgePoint], ExtractionMetrics]:
        return extract_knowledge_points(
            chunks,
            course_id=course_id,
            class_id=class_id,
            llm=llm,
            locator=locator,
            max_workers=self.max_workers,
            course_name=self.course_name,
            dedup_threshold=self.dedup_threshold,
            run_id=self.run_id,
            on_progress=on_progress,
        )


def extract_knowledge_points(
    chunks: list[SectionChunk],
    *,
    course_id: str,
    class_id: str,
    llm: LLMClient,
    locator: AnchorLocator,
    max_workers: int = 6,
    course_name: str = "",
    dedup_threshold: float = 0.85,
    run_id: Optional[str] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> tuple[list[KnowledgePoint], ExtractionMetrics]:
    """从 SectionChunk 列表并发抽取知识点，返回去重后的 KnowledgePoint[] 与覆盖率统计。"""
    doc_id = chunks[0].document_id if chunks else ""
    metrics = ExtractionMetrics(document_id=doc_id, total_sections=len(chunks))
    if not chunks:
        return [], metrics

    chunks = [part for chunk in chunks for part in _budget_chunks(chunk, llm, course_name)]
    total = len(chunks)
    metrics.total_sections = total
    if on_progress is not None:
        on_progress(0, total)

    def _run(chunk: SectionChunk) -> _SectionOutcome:
        return _process_single_chunk(
            chunk,
            llm=llm,
            locator=locator,
            course_name=course_name,
            run_id=run_id,
        )

    if max_workers > 1 and total > 1:
        outcomes: list[_SectionOutcome] = [None] * total  # type: ignore[list-item]
        done = 0
        with ThreadPoolExecutor(max_workers=min(max_workers, total)) as pool:
            future_to_idx = {
                pool.submit(_run, chunk): idx
                for idx, chunk in enumerate(chunks)
            }
            for fut in as_completed(future_to_idx):
                idx = future_to_idx[fut]
                outcomes[idx] = fut.result()
                done += 1
                if on_progress is not None:
                    on_progress(done, total)
    else:
        outcomes = []
        for idx, c in enumerate(chunks, 1):
            outcomes.append(_run(c))
            if on_progress is not None:
                on_progress(idx, total)

    all_candidates: list[_GroundedCandidate] = []
    for section, oc in enumerate(outcomes, 1):
        if oc.failed:
            metrics.sections_failed += 1
        elif oc.had_raw_candidates:
            metrics.sections_with_candidates += 1
        else:
            metrics.sections_without_candidates += 1

        for item in oc.candidate_decisions:
            metrics.candidate_decisions.append({"section": section, **item})
        metrics.exact_count += oc.exact
        metrics.normalized_count += oc.normalized
        metrics.fuzzy_count += oc.fuzzy
        metrics.failed_quote_count += oc.failed_quotes
        all_candidates.extend(oc.candidates)

    kps = _merge_candidates_globally(
        all_candidates,
        course_id=course_id,
        class_id=class_id,
        dedup_threshold=dedup_threshold,
    )
    return kps, metrics
