"""[成员甲] 三级引文定位器（实现 AnchorLocator）。

匹配顺序：
1. exact：在单 block 的 raw_text 中直接命中；
2. normalized（单块）：对 quote 与 block 执行同一套归一化后命中；
3. normalized（方案 B 跨相邻双块拼接）：单块未命中时，尝试相邻两个同文档 block 拼接命中；
4. fuzzy：优先使用 rapidfuzz（无该依赖时自动回退 difflib），仅用于诊断/复核，不直接投放学生。
"""

from __future__ import annotations

import bisect
from difflib import SequenceMatcher
from typing import Optional

from app.core.schemas import Anchor, ParsedBlock
from app.parsers.normalize import normalize_text, normalize_with_map

try:
    from rapidfuzz import fuzz as _rf_fuzz
except ImportError:  # pragma: no cover - 离线最小环境回退
    _rf_fuzz = None


def _ensure_norm(block: ParsedBlock) -> tuple[str, list[int]]:
    """若 block 尚未填充 index_map，则现场计算以保证定位健壮。"""
    if block.norm_text and len(block.index_map) == len(block.norm_text):
        return block.norm_text, block.index_map
    return normalize_with_map(block.raw_text)


def _raw_span_to_norm_span(
    raw_start: int,
    raw_end: int,
    index_map: list[int],
    norm_len: int,
) -> tuple[int, int]:
    if not index_map:
        return (0, min(norm_len, max(0, raw_end - raw_start)))
    norm_start = bisect.bisect_left(index_map, raw_start)
    norm_end = bisect.bisect_left(index_map, raw_end)
    norm_start = min(norm_start, norm_len)
    norm_end = max(norm_start, min(norm_end, norm_len))
    return (norm_start, norm_end)


def _fuzzy_align(norm_quote: str, norm_text: str) -> tuple[float, int, int]:
    """返回 (相似度 0..1, dest_start, dest_end)。"""
    if not norm_quote or not norm_text:
        return (0.0, 0, 0)

    # 若整个 block 比 quote 还短，禁止使用 partial_ratio（避免短标题被长引文反向 100% 命中）
    if len(norm_text) < len(norm_quote):
        if _rf_fuzz is not None:
            score = float(_rf_fuzz.ratio(norm_quote, norm_text)) / 100.0
        else:
            score = SequenceMatcher(None, norm_quote, norm_text, autojunk=False).ratio()
        return (score, 0, len(norm_text))

    if _rf_fuzz is not None:
        alignment = _rf_fuzz.partial_ratio_alignment(norm_quote, norm_text)
        if alignment is None:
            return (0.0, 0, 0)
        return (
            float(alignment.score) / 100.0,
            int(alignment.dest_start),
            int(alignment.dest_end),
        )

    # 无 rapidfuzz 时的纯 Python 兜底：基于最长公共子串定位局部窗口
    matcher = SequenceMatcher(None, norm_quote, norm_text, autojunk=False)
    match = matcher.find_longest_match(0, len(norm_quote), 0, len(norm_text))
    if match.size == 0:
        return (0.0, 0, 0)
    win_start = max(0, match.b - match.a)
    win_end = min(len(norm_text), win_start + len(norm_quote))
    window = norm_text[win_start:win_end]
    ratio = SequenceMatcher(None, norm_quote, window, autojunk=False).ratio()
    return (ratio, win_start, win_end)


class DefaultAnchorLocator:
    """实现 app.core.interfaces.AnchorLocator 协议的标准定位器。"""

    def locate_quote(
        self,
        quote: str,
        blocks: list[ParsedBlock],
        *,
        fuzzy_threshold: float = 0.85,
    ) -> Optional[Anchor]:
        return locate_quote(quote, blocks, fuzzy_threshold=fuzzy_threshold)


def locate_quote(
    quote: str,
    blocks: list[ParsedBlock],
    *,
    fuzzy_threshold: float = 0.85,
) -> Optional[Anchor]:
    """在给定 blocks 中定位 quote，返回带偏移与匹配级别的 Anchor，未命中返回 None。"""
    cleaned_quote = quote.strip()
    if not cleaned_quote or not blocks:
        return None

    prepared: list[tuple[ParsedBlock, str, list[int]]] = []
    for blk in blocks:
        norm_text, idx_map = _ensure_norm(blk)
        prepared.append((blk, norm_text, idx_map))

    # 1. Exact 匹配（单 block raw_text）
    for blk, norm_text, idx_map in prepared:
        raw_pos = blk.raw_text.find(cleaned_quote)
        if raw_pos != -1:
            raw_end = raw_pos + len(cleaned_quote)
            norm_start, norm_end = _raw_span_to_norm_span(
                raw_pos, raw_end, idx_map, len(norm_text)
            )
            return Anchor(
                document_id=blk.document_id,
                page=blk.page,
                block_id=blk.block_id,
                start=norm_start,
                end=norm_end,
                quote=cleaned_quote,
                match="exact",
                occurrence=0,
            )

    norm_quote = normalize_text(cleaned_quote)
    if not norm_quote:
        return None

    # 2a. Normalized 匹配（单 block norm_text）
    for blk, norm_text, _ in prepared:
        pos = norm_text.find(norm_quote)
        if pos != -1:
            return Anchor(
                document_id=blk.document_id,
                page=blk.page,
                block_id=blk.block_id,
                start=pos,
                end=pos + len(norm_quote),
                quote=cleaned_quote,
                match="normalized",
                occurrence=0,
            )

    # 2b. Normalized 跨相邻双块拼接匹配（方案 B）
    for i in range(len(prepared) - 1):
        b1, norm1, _ = prepared[i]
        b2, norm2, _ = prepared[i + 1]
        if b1.document_id != b2.document_id or not norm1 or not norm2:
            continue
        for sep in ("", " "):
            joined = norm1 + sep + norm2
            pos = joined.find(norm_quote)
            if pos != -1:
                match_end = pos + len(norm_quote)
                # 确认确实跨越了两个 block 的边界
                if pos < len(norm1) < match_end:
                    return Anchor(
                        document_id=b1.document_id,
                        page=b1.page,
                        block_id=b1.block_id,
                        start=pos,
                        end=len(norm1),
                        quote=cleaned_quote,
                        match="normalized",
                        occurrence=0,
                    )

    # 3. Fuzzy 匹配（仅用于排查/人工复核，不直接投放学生）
    best_score = 0.0
    best_anchor: Optional[Anchor] = None
    for blk, norm_text, _ in prepared:
        score, start, end = _fuzzy_align(norm_quote, norm_text)
        if score > best_score:
            best_score = score
            best_anchor = Anchor(
                document_id=blk.document_id,
                page=blk.page,
                block_id=blk.block_id,
                start=start,
                end=end,
                quote=cleaned_quote,
                match="fuzzy",
                occurrence=0,
            )

    if best_anchor is not None and best_score >= fuzzy_threshold:
        return best_anchor

    return None
