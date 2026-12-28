"""安全的轻量级 Markdown / 表格渲染与长 ID 截断过滤器（先 escape 后组装标签，严格防 XSS）。"""

from __future__ import annotations

import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_sep(cells: list[str]) -> bool:
    return bool(cells) and all(_SEP_CELL_RE.match(c) for c in cells)


def _render_table_html(rows: list[list[str]]) -> str:
    if len(rows) < 2:
        return ""
    header = rows[0]
    body_rows = rows[2:] if _is_table_sep(rows[1]) else rows[1:]
    head_html = "".join(f"<th>{escape(c)}</th>" for c in header)
    body_html = "".join(
        "<tr>" + "".join(f"<td>{escape(c)}</td>" for c in r) + "</tr>"
        for r in body_rows
    )
    return (
        '<div class="table-wrap md-table-wrap">'
        f'<table class="md-table"><thead><tr>{head_html}</tr></thead>'
        f"<tbody>{body_html}</tbody></table></div>"
    )


def _expand_inline_table(text: str) -> str:
    """将单行内联的 `| A | B | | --- | --- | | 1 | 2 |` 拆回多行管道表格。"""
    if "\n" not in text and "| |" in text and "---" in text:
        return text.replace("| |", "|\n|")
    return text


def _parse_pipe_table_lines(lines: list[str], start: int) -> tuple[str | None, int]:
    """从 lines[start] 尝试解析连续的 Markdown 管道表格，失败返回 (None, start)。"""
    if start + 1 >= len(lines):
        return None, start
    if "|" not in lines[start] or "|" not in lines[start + 1]:
        return None, start
    head_cells = _split_pipe_row(lines[start])
    sep_cells = _split_pipe_row(lines[start + 1])
    if len(head_cells) < 2 or not _is_table_sep(sep_cells):
        return None, start
    rows = [head_cells, sep_cells]
    idx = start + 2
    while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
        rows.append(_split_pipe_row(lines[idx]))
        idx += 1
    return _render_table_html(rows), idx


@register.filter(name="short_id")
def short_id(value: object, length: int = 14) -> str:
    """对长哈希 ID 做显示截断（完整值由模板放在 title 属性中悬停查看）。"""
    text = str(value or "")
    if len(text) <= length:
        return text
    return f"{text[:length]}…"


@register.filter(name="render_markdown")
def render_markdown(value: object) -> str:
    """安全渲染受限 Markdown（##/### 标题、- 无序列表、管道表格、段落）。"""
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""
    lines = raw.split("\n")
    out: list[str] = []
    list_buf: list[str] = []
    i = 0

    def _flush_list() -> None:
        if list_buf:
            out.append("<ul>" + "".join(f"<li>{item}</li>" for item in list_buf) + "</ul>")
            list_buf.clear()

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            _flush_list()
            i += 1
            continue

        table_html, next_i = _parse_pipe_table_lines(lines, i)
        if table_html is not None:
            _flush_list()
            out.append(table_html)
            i = next_i
            continue

        if stripped.startswith("### "):
            _flush_list()
            out.append(f"<h4>{escape(stripped[4:].strip())}</h4>")
            i += 1
            continue
        if stripped.startswith("## "):
            _flush_list()
            out.append(f"<h3>{escape(stripped[3:].strip())}</h3>")
            i += 1
            continue
        if stripped.startswith("- "):
            list_buf.append(escape(stripped[2:].strip()))
            i += 1
            continue

        _flush_list()
        out.append(f"<p>{escape(stripped)}</p>")
        i += 1

    _flush_list()
    return mark_safe("".join(out))


@register.filter(name="render_stem")
def render_stem(value: object) -> str:
    """渲染题干：纯文本严格转义；若含 Markdown 表格（含单行内联形式）则转为 HTML 表格。"""
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if "|" not in raw or "---" not in raw:
        return escape(raw)

    # 先将单行内联“前置说明 | col1 | col2 | | --- | --- | | v1 | v2 | 后置提问”拆开
    expanded = _expand_inline_table(raw)
    lines = expanded.split("\n")

    # 处理表格前导文本与首个表格行粘在同一行的情况
    normalized_lines: list[str] = []
    for line in lines:
        if "|" in line and not line.lstrip().startswith("|"):
            first_pipe = line.index("|")
            prefix = line[:first_pipe].strip()
            rest = line[first_pipe:].strip()
            if prefix:
                normalized_lines.append(prefix)
            normalized_lines.append(rest)
        else:
            normalized_lines.append(line)

    out: list[str] = []
    i = 0
    found_table = False
    while i < len(normalized_lines):
        table_html, next_i = _parse_pipe_table_lines(normalized_lines, i)
        if table_html is not None:
            found_table = True
            # 若最后一行管道后还紧跟提问文本，拆出来放到表格下方
            last_raw = normalized_lines[next_i - 1].strip()
            tail_text = ""
            if "|" in last_raw and not last_raw.endswith("|"):
                last_pipe = last_raw.rfind("|")
                tail_text = last_raw[last_pipe + 1 :].strip()
                if tail_text:
                    # 去掉尾行最后一个单元格中的尾随提问，重渲染表格
                    patched = list(normalized_lines[: next_i - 1]) + [last_raw[: last_pipe + 1]]
                    table_html, _ = _parse_pipe_table_lines(patched, i)
            if table_html:
                out.append(table_html)
            if tail_text:
                out.append(f'<p class="stem-text">{escape(tail_text)}</p>')
            i = next_i
            continue

        stripped = normalized_lines[i].strip()
        if stripped:
            out.append(f'<p class="stem-text">{escape(stripped)}</p>')
        i += 1

    if not found_table:
        return escape(raw)
    return mark_safe("".join(out))
