"""[成员甲] 有文字层 PDF 页面解析、页眉页脚去重、双栏阅读顺序与扫描页检测。

特性：
1. 按物理页码（1-based）提取带坐标与字号的文本行；
2. 基于位置（顶部/底部 8%）+ 多页重复频率（>=30%）自动过滤页眉页脚与页码；
3. 自动检测双栏版面并按左栏→右栏阅读顺序重组；
4. 无文字层但含图片的页面记入 ParseReport.needs_ocr_pages；
5. 基于字号与章节编号识别标题并更新 section_path。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re
import os
import subprocess
import math
import time
import threading
from contextvars import ContextVar
from typing import Callable
from io import BytesIO
from statistics import median

import pdfplumber

from app.core.schemas import ParsedBlock, ParseReport
from app.parsers.normalize import normalize_with_map

_PURE_PAGE_NUM_RE = re.compile(r"^\s*(第\s*)?\d+(\s*/\s*\d+)?(\s*页)?\s*$")
_SECTION_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十\d]+[章节讲篇]\s*\S*|\d+(\.\d+){1,2}\s+\S+|[一二三四五六七八九十]+、\S+)"
)
_SKIP_TITLE_RE = re.compile(
    r"^(目录|contents|outline|agenda|致谢|谢谢|thanks?|thank\s+you|q\s*&\s*a)$",
    re.IGNORECASE,
)
_GARBLED_SYM_SET = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def _is_garbled_text(text: str) -> bool:
    """检测 PDF 字体缺失 ToUnicode CMap 导致的符号乱码（如 '!"#$%&'('）。"""
    compact = "".join(ch for ch in text if not ch.isspace())
    if len(compact) < 4:
        return False
    cjk_cnt = sum(1 for ch in compact if 0x4E00 <= ord(ch) <= 0x9FFF)
    if cjk_cnt > 0:
        return False
    sym_cnt = sum(1 for ch in compact if ch in _GARBLED_SYM_SET)
    # 标点符号占比 >= 50% 且包含非正常代码标点（如 ! " # $ % &）时判为编码乱码
    has_weird_sym = any(ch in compact for ch in "\"#$%&'")
    return has_weird_sym and (sym_cnt / len(compact) >= 0.45)


@dataclass
class _VisualLine:
    top: float
    bottom: float
    x0: float
    x1: float
    text: str
    avg_size: float


def _group_words_to_lines(words: list[dict], y_tol: float = 4.0) -> list[_VisualLine]:
    if not words:
        return []
    sorted_words = sorted(words, key=lambda w: (round(float(w["top"]), 1), float(w["x0"])))
    raw_lines: list[list[dict]] = []

    for w in sorted_words:
        w_top = float(w["top"])
        if raw_lines and abs(w_top - float(raw_lines[-1][0]["top"])) <= y_tol:
            raw_lines[-1].append(w)
        else:
            raw_lines.append([w])

    lines: list[_VisualLine] = []
    for line_words in raw_lines:
        line_words.sort(key=lambda w: float(w["x0"]))
        text = " ".join(str(w["text"]).strip() for w in line_words if str(w["text"]).strip()).strip()
        if not text:
            continue
        sizes = [float(w.get("size", 12.0) or 12.0) for w in line_words]
        lines.append(
            _VisualLine(
                top=min(float(w["top"]) for w in line_words),
                bottom=max(float(w["bottom"]) for w in line_words),
                x0=min(float(w["x0"]) for w in line_words),
                x1=max(float(w["x1"]) for w in line_words),
                text=text,
                avg_size=sum(sizes) / len(sizes),
            )
        )
    return lines


def _order_lines_with_columns(
    words: list[dict],
    page_width: float,
    page_height: float,
) -> list[_VisualLine]:
    """检测是否存在双栏正文；若是，先按栏拆分再各自成行，否则整页成行。"""
    if not words or page_width <= 0:
        return _group_words_to_lines(words)

    mid = page_width / 2.0
    title_cutoff = page_height * 0.16
    top_words = [w for w in words if float(w["top"]) < title_cutoff]
    body_words = [w for w in words if float(w["top"]) >= title_cutoff]

    if len(body_words) < 12:
        return _group_words_to_lines(words)

    left_words = [w for w in body_words if float(w["x1"]) <= mid + 4]
    right_words = [w for w in body_words if float(w["x0"]) >= mid - 4]
    crossing_words = [
        w for w in body_words if float(w["x0"]) < mid - 12 and float(w["x1"]) > mid + 12
    ]

    is_two_col = (
        len(left_words) >= 6
        and len(right_words) >= 6
        and len(crossing_words) <= max(1, int(len(body_words) * 0.08))
    )
    if not is_two_col:
        return _group_words_to_lines(words)

    return (
        _group_words_to_lines(top_words)
        + _group_words_to_lines(left_words)
        + _group_words_to_lines(right_words)
    )


_OCR_LOCK = threading.Lock()
_OCR_DEADLINE = ContextVar("ocr_deadline", default=None)
_OCR_CANCELLED = ContextVar("ocr_cancelled", default=None)


def _limit(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        return value if math.isfinite(value) and value > 0 else default
    except ValueError:
        return default


def _ocr_page(page, binary: str) -> str:
    """Render within the pixel budget and bound the OCR subprocess by remaining time."""
    width, height = float(page.width), float(page.height)
    if not math.isfinite(width * height) or width <= 0 or height <= 0:
        raise ValueError("invalid page dimensions")
    pixels = _limit("COURSEWARE_OCR_MAX_PIXELS", 16_000_000)
    # Reserve a pixel on each edge for renderer rounding.
    # Bound ceil(width * scale) * ceil(height * scale), including extreme aspect ratios.
    perimeter = width + height
    pixel_scale = (2 * max(0, pixels - 1) /
                   (perimeter + math.sqrt(perimeter * perimeter + 4 * width * height * max(0, pixels - 1))))
    scale = min(3.0, 2600 / max(width, height), pixel_scale)
    if scale <= 0:
        raise ValueError("pixel budget too small")
    image = page.to_image(resolution=72 * scale).original
    buf = BytesIO()
    image.save(buf, format="PNG")
    deadline = _OCR_DEADLINE.get()
    timeout = _limit("COURSEWARE_OCR_PAGE_SECONDS", 30)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("OCR total budget exhausted")
    process = subprocess.Popen(
        [binary, "stdin", "stdout", "-l", "chi_sim+eng"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    end = time.monotonic() + timeout
    pending_input = buf.getvalue()
    try:
        while True:
            cancel = _OCR_CANCELLED.get()
            if cancel and cancel():
                raise InterruptedError("OCR cancelled")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            try:
                stdout, stderr = process.communicate(input=pending_input, timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                pending_input = None
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
        return stdout.decode("utf-8", errors="replace").strip()
    except BaseException:
        process.kill()
        process.communicate()
        raise



def parse_pdf_blocks(
    file_path: str,
    document_id: str,
    *, cancelled: Callable[[], bool] | None = None,
) -> tuple[list[ParsedBlock], ParseReport]:
    """解析有文字层的 PDF 文件，输出按页排序的 ParsedBlock 列表与诊断报告。"""
    blocks: list[ParsedBlock] = []
    skipped_pages: list[int] = []
    needs_ocr_pages: list[int] = []
    warnings: list[str] = []

    page_lines_data: list[tuple[int, float, list[_VisualLine]]] = []
    edge_text_counts: Counter[str] = Counter()
    all_sizes: list[float] = []

    ocr_binary = os.getenv("COURSEWARE_OCR_BIN")
    ocr_attempts = 0
    failures = 0
    stop_reason = ""
    deadline = time.monotonic() + _limit("COURSEWARE_OCR_TOTAL_SECONDS", 120)
    max_pages = int(_limit("COURSEWARE_OCR_MAX_PAGES", 30))
    max_failures = int(_limit("COURSEWARE_OCR_MAX_FAILURES", 3))
    with pdfplumber.open(file_path) as pdf:
        total_pages = len(pdf.pages)

        # 第一遍：提取每页视觉行、统计字号与页眉页脚候选
        for page_idx, page in enumerate(pdf.pages, start=1):
            width = float(page.width or 0)
            height = float(page.height or 0)
            words = page.extract_words(
                extra_attrs=["size"],
                keep_blank_chars=False,
                use_text_flow=False,
            )
            char_count = sum(len(str(w.get("text", ""))) for w in words)

            if char_count < 10:
                if page.images:
                    if cancelled and cancelled():
                        stop_reason = "已取消"
                    elif not ocr_binary:
                        stop_reason = "OCR 未启用或不可用"
                    elif not stop_reason and ocr_attempts >= max_pages:
                        stop_reason = "达到页数上限"
                    elif not stop_reason and time.monotonic() >= deadline:
                        stop_reason = "总预算耗尽"
                    if not stop_reason:
                        remaining = deadline - time.monotonic()
                        acquired = _OCR_LOCK.acquire(timeout=max(0, remaining))
                        if not acquired:
                            stop_reason = "等待 OCR 并发资源时总预算耗尽"
                        else:
                            ocr_attempts += 1
                            token = _OCR_DEADLINE.set(deadline)
                            cancel_token = _OCR_CANCELLED.set(cancelled)
                            try:
                                text = _ocr_page(page, ocr_binary)
                                norm, mapping = normalize_with_map(text)
                                if len(norm) < 10:
                                    raise ValueError("识别文字不足")
                            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                                failures += 1
                                warnings.append(f"第{page_idx}页 OCR 失败：{type(exc).__name__}")
                                if isinstance(exc, FileNotFoundError):
                                    stop_reason = "OCR 可执行文件不可用"
                                elif failures >= max_failures:
                                    stop_reason = "连续失败达到上限"
                            else:
                                failures = 0
                                blocks.append(ParsedBlock(
                                    document_id=document_id, page=page_idx,
                                    block_id=f"p{page_idx}-b1", section_path=f"Page {page_idx}",
                                    raw_text=text, norm_text=norm, index_map=mapping,
                                ))
                                warnings.append(f"第{page_idx}页使用 OCR，公式与符号需人工核对")
                                continue
                            finally:
                                _OCR_CANCELLED.reset(cancel_token)
                                _OCR_DEADLINE.reset(token)
                                _OCR_LOCK.release()
                    if stop_reason:
                        warnings.append(f"第{page_idx}页 OCR 跳过：{stop_reason}")
                    needs_ocr_pages.append(page_idx)
                else:
                    skipped_pages.append(page_idx)
                continue

            lines = _order_lines_with_columns(words, width, height)
            if not lines:
                skipped_pages.append(page_idx)
                continue

            seen_edge: set[str] = set()
            for ln in lines:
                all_sizes.append(ln.avg_size)
                if height > 0 and (ln.top < height * 0.09 or ln.bottom > height * 0.91):
                    if len(ln.text) <= 50:
                        seen_edge.add(ln.text)
            for et in seen_edge:
                edge_text_counts[et] += 1

            page_lines_data.append((page_idx, height, lines))

    median_size = median(all_sizes) if all_sizes else 12.0
    repeat_threshold = max(3, int(total_pages * 0.3))
    repeated_headers_footers = {
        txt for txt, cnt in edge_text_counts.items() if cnt >= repeat_threshold
    }

    last_section = ""
    garbled_pages: list[int] = []

    # 第二遍：过滤页眉页脚、乱码行、识别标题并按行距合并为段落块
    for page_idx, height, lines in page_lines_data:
        clean_lines: list[_VisualLine] = []
        had_garbled = False
        for ln in lines:
            if _PURE_PAGE_NUM_RE.match(ln.text):
                continue
            if _is_garbled_text(ln.text):
                had_garbled = True
                continue
            if (
                height > 0
                and (ln.top < height * 0.09 or ln.bottom > height * 0.91)
                and ln.text in repeated_headers_footers
            ):
                continue
            clean_lines.append(ln)

        if had_garbled:
            garbled_pages.append(page_idx)

        if not clean_lines:
            skipped_pages.append(page_idx)
            continue

        # 识别本页首个标题行作为 section_path
        page_title = ""
        for ln in clean_lines[:3]:
            is_big = ln.avg_size >= median_size * 1.18 and len(ln.text) <= 50
            is_heading = bool(_SECTION_HEADING_RE.match(ln.text)) and len(ln.text) <= 50
            if is_big or is_heading:
                page_title = ln.text.strip()
                break

        if page_title:
            section_path = page_title
            last_section = page_title
        else:
            section_path = last_section or f"Page {page_idx}"

        total_chars = sum(len(ln.text) for ln in clean_lines)
        if page_title and _SKIP_TITLE_RE.match(page_title) and total_chars < 120:
            skipped_pages.append(page_idx)
            continue

        # 按垂直间距合并为段落块
        para_groups: list[list[_VisualLine]] = []
        for ln in clean_lines:
            if not para_groups:
                para_groups.append([ln])
                continue
            prev = para_groups[-1][-1]
            line_h = max(8.0, prev.bottom - prev.top)
            v_gap = ln.top - prev.bottom
            is_new_heading = (
                (ln.avg_size >= median_size * 1.18 and len(ln.text) <= 50)
                or bool(_SECTION_HEADING_RE.match(ln.text))
            )
            # 行距过大、发生换栏（top 明显回跳）或遇到新标题 -> 切新段落块
            if v_gap > line_h * 1.45 or v_gap < -line_h * 1.5 or is_new_heading:
                para_groups.append([ln])
            else:
                para_groups[-1].append(ln)

        block_seq = 1
        for group in para_groups:
            raw_text = "\n".join(ln.text for ln in group).strip()
            norm_text, idx_map = normalize_with_map(raw_text)
            if not norm_text:
                continue
            blocks.append(
                ParsedBlock(
                    document_id=document_id,
                    page=page_idx,
                    block_id=f"p{page_idx}-b{block_seq}",
                    section_path=section_path,
                    raw_text=raw_text,
                    norm_text=norm_text,
                    index_map=idx_map,
                )
            )
            block_seq += 1

    if needs_ocr_pages:
        warnings.append(
            f"共 {len(needs_ocr_pages)} 页疑似扫描/纯图页（无文字层），已跳过并记录"
        )
    if garbled_pages:
        warnings.append(
            f"共 {len(garbled_pages)} 页检测到字体编码缺失乱码（已自动过滤），页码示例: {garbled_pages[:5]}"
        )

    report = ParseReport(
        document_id=document_id,
        file_type="pdf",
        total_pages=total_pages,
        skipped_pages=sorted(set(skipped_pages)),
        needs_ocr_pages=sorted(set(needs_ocr_pages)),
        warnings=warnings,
    )
    blocks.sort(key=lambda block: block.page)
    return blocks, report
