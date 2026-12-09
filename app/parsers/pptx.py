"""[成员甲] PPTX 幻灯片标题、正文、组合文本框与表格提取。

特性：
1. 优先提取 slide.shapes.title 作为本页标题；
2. 递归展开组合图形（GROUP），按 (top, left) 版面阅读顺序读取；
3. 自动过滤页脚/页码/日期占位符与纯数字页码；
4. 提取表格单元格文字（自动去重合并单元格重复项），拼为结构化行文本块；
5. 自动识别目录/致谢/纯图空页并记入 ParseReport.skipped_pages。
"""

from __future__ import annotations

from collections import Counter
import re
from typing import Iterable

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

from app.core.schemas import ParsedBlock, ParseReport
from app.parsers.normalize import normalize_with_map

_SKIP_PLACEHOLDER_TYPES = {
    PP_PLACEHOLDER.SLIDE_NUMBER,
    PP_PLACEHOLDER.FOOTER,
    PP_PLACEHOLDER.DATE,
    PP_PLACEHOLDER.HEADER,
}

_PURE_PAGE_NUM_RE = re.compile(r"^\s*\d+(\s*/\s*\d+)?\s*$")
_SKIP_TITLE_RE = re.compile(
    r"^(目录|contents|outline|agenda|致谢|谢谢|thanks?|thank\s+you|q\s*&\s*a|结束语)$",
    re.IGNORECASE,
)


def _iter_leaf_shapes(shapes: Iterable, offset_top: int = 0, offset_left: int = 0):
    """递归展开组合图形，返回 (abs_top, abs_left, shape)。"""
    for shape in shapes:
        top = offset_top + int(getattr(shape, "top", 0) or 0)
        left = offset_left + int(getattr(shape, "left", 0) or 0)
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP and hasattr(shape, "shapes"):
            yield from _iter_leaf_shapes(shape.shapes, top, left)
        else:
            yield (top, left, shape)


def _is_ignored_placeholder(shape) -> bool:
    if not getattr(shape, "is_placeholder", False):
        return False
    try:
        return shape.placeholder_format.type in _SKIP_PLACEHOLDER_TYPES
    except Exception:
        return False


def _extract_text_frame(shape) -> str:
    if not getattr(shape, "has_text_frame", False):
        return ""
    lines: list[str] = []
    for para in shape.text_frame.paragraphs:
        text = "".join(run.text for run in para.runs).strip() or para.text.strip()
        if text:
            lines.append(text)
    # PPTX 文本框内不同 paragraph 通常是独立要点，用空行分隔以防归一化时粘连
    return "\n\n".join(lines).strip()


def _extract_table(shape) -> str:
    """提取表格文字，自动跳过合并单元格导致的重复 cell 引用。"""
    if not getattr(shape, "has_table", False):
        return ""
    rows_text: list[str] = []
    seen_tc: set[int] = set()
    for row in shape.table.rows:
        cells: list[str] = []
        for cell in row.cells:
            tc_id = id(cell._tc)
            if tc_id in seen_tc:
                continue
            seen_tc.add(tc_id)
            cell_txt = " ".join(
                p.text.strip() for p in cell.text_frame.paragraphs if p.text.strip()
            ).strip()
            if cell_txt:
                cells.append(cell_txt)
        if cells:
            rows_text.append(" | ".join(cells))
    return "\n".join(rows_text).strip()


def parse_pptx_blocks(
    file_path: str,
    document_id: str,
) -> tuple[list[ParsedBlock], ParseReport]:
    """解析 PPTX 文件，输出按页排序的 ParsedBlock 列表与诊断报告。"""
    prs = Presentation(file_path)
    total_slides = len(prs.slides)
    blocks: list[ParsedBlock] = []
    skipped_pages: list[int] = []
    warnings: list[str] = []

    # 第一遍：收集每页原始文本，识别多页重复出现的短页眉/页脚/版权提示
    slide_raw_data: list[tuple[int, str, list[str], int]] = []
    short_text_pages: Counter[str] = Counter()

    for page_idx, slide in enumerate(prs.slides, start=1):
        title_shape = slide.shapes.title
        title_text = _extract_text_frame(title_shape) if title_shape is not None else ""
        title_id = id(title_shape) if title_shape is not None else None

        leaf_items = list(_iter_leaf_shapes(slide.shapes))
        leaf_items.sort(key=lambda item: (item[0], item[1]))

        raw_chunks: list[str] = []
        table_count = 0
        seen_on_slide: set[str] = set()

        for _, _, shape in leaf_items:
            if id(shape) == title_id:
                continue
            if _is_ignored_placeholder(shape):
                continue

            if getattr(shape, "has_table", False):
                tbl_txt = _extract_table(shape)
                if tbl_txt:
                    raw_chunks.append(tbl_txt)
                    table_count += 1
            elif getattr(shape, "has_text_frame", False):
                txt = _extract_text_frame(shape)
                if txt and not _PURE_PAGE_NUM_RE.match(txt):
                    raw_chunks.append(txt)
                    if len(txt) <= 40:
                        seen_on_slide.add(txt)

        for st in seen_on_slide:
            short_text_pages[st] += 1

        slide_raw_data.append((page_idx, title_text, raw_chunks, table_count))

    # 出现于 >= 30% 页面（且至少 3 页）的短文本视为重复页眉/页脚并剔除
    repeat_threshold = max(3, int(total_slides * 0.3))
    repeated_boilerplate = {
        txt for txt, cnt in short_text_pages.items() if cnt >= repeat_threshold
    }

    last_section = ""

    # 第二遍：过滤重复页眉页脚、识别跳过页、构建 ParsedBlock
    for page_idx, title_text, raw_chunks, table_count in slide_raw_data:
        filtered_chunks = [c for c in raw_chunks if c not in repeated_boilerplate]

        effective_title = title_text.replace("\n", " ").strip()
        if not effective_title and filtered_chunks and len(filtered_chunks[0]) <= 40:
            effective_title = filtered_chunks[0].replace("\n", " ").strip()

        if effective_title:
            section_path = effective_title
            last_section = effective_title
        else:
            section_path = last_section or f"Slide {page_idx}"

        total_body_chars = sum(len(c) for c in filtered_chunks)
        if total_body_chars == 0:
            skipped_pages.append(page_idx)
            continue
        if effective_title and _SKIP_TITLE_RE.match(effective_title) and total_body_chars < 120:
            skipped_pages.append(page_idx)
            continue
        # 纯章节过渡页（无正文，仅重复了标题文字且总长 <= 30 字）
        if (
            len(filtered_chunks) == 1
            and filtered_chunks[0].replace("\n", " ").strip() == effective_title
            and total_body_chars <= 30
        ):
            skipped_pages.append(page_idx)
            continue

        block_seq = 1
        if title_text and not _PURE_PAGE_NUM_RE.match(title_text):
            norm_t, idx_map = normalize_with_map(title_text)
            if norm_t:
                blocks.append(
                    ParsedBlock(
                        document_id=document_id,
                        page=page_idx,
                        block_id=f"p{page_idx}-b{block_seq}",
                        section_path=section_path,
                        raw_text=title_text,
                        norm_text=norm_t,
                        index_map=idx_map,
                    )
                )
                block_seq += 1

        for chunk in filtered_chunks:
            norm_c, idx_map = normalize_with_map(chunk)
            if not norm_c:
                continue
            blocks.append(
                ParsedBlock(
                    document_id=document_id,
                    page=page_idx,
                    block_id=f"p{page_idx}-b{block_seq}",
                    section_path=section_path,
                    raw_text=chunk,
                    norm_text=norm_c,
                    index_map=idx_map,
                )
            )
            block_seq += 1

        if table_count > 0:
            warnings.append(f"第 {page_idx} 张含 {table_count} 个表格，已按行提取单元格文字")

    report = ParseReport(
        document_id=document_id,
        file_type="pptx",
        total_pages=total_slides,
        skipped_pages=skipped_pages,
        needs_ocr_pages=[],
        warnings=warnings,
    )
    return blocks, report
