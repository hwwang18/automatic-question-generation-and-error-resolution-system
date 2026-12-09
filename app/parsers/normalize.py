"""[成员甲] NFKC 文本归一化与块内字符索引映射。

设计要点：
1. 统一全半角（NFKC）、引号与破折号；
2. 合并英文行尾连字符断行（word-\\nnext -> wordnext）；
3. 合并中文行尾无句末标点的断行，不插入多余空格；
4. 同步维护 index_map（norm_text 下标 -> raw_text 下标），支持块内高亮反查。
"""

from __future__ import annotations

import unicodedata

_PUNCT_TRANSLATE = {
    "“": '"',
    "”": '"',
    "‘": "'",
    "’": "'",
    "—": "-",
    "–": "-",
    "―": "-",
    "−": "-",
}

_ZH_SENTENCE_END = set("。！？!?；;")
_ZH_WRAP_PUNCT = set("“”‘’《》【】（）「」『』\"'()[]")


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def _is_cjk_joinable(ch: str) -> bool:
    return bool(ch) and (_is_cjk(ch) or ch in _ZH_WRAP_PUNCT)


def _is_ascii_letter(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def _next_non_space(text: str, start: int) -> tuple[int, str]:
    n = len(text)
    i = start
    while i < n and text[i] in " \t\r\n\u00a0\u3000":
        i += 1
    return (i, text[i]) if i < n else (n, "")


def normalize_with_map(raw_text: str) -> tuple[str, list[int]]:
    """将原文归一化并返回 (norm_text, index_map)。"""
    norm_chars: list[str] = []
    index_map: list[int] = []
    n = len(raw_text)
    i = 0

    while i < n:
        ch = raw_text[i]

        # 统一忽略 \r
        if ch == "\r":
            i += 1
            continue

        # 英文行尾连字符断行：word-\nnext -> wordnext
        if ch == "-" and norm_chars and _is_ascii_letter(norm_chars[-1]):
            j = i + 1
            if j < n and raw_text[j] == "\r":
                j += 1
            if j < n and raw_text[j] == "\n":
                nxt_idx, nxt_ch = _next_non_space(raw_text, j + 1)
                if nxt_ch and _is_ascii_letter(nxt_ch):
                    i = nxt_idx
                    continue

        # 换行处理
        if ch == "\n":
            # 检查是否为空行（段落边界）
            j = i + 1
            blank_line = False
            while j < n and raw_text[j] in " \t\r\u00a0\u3000":
                j += 1
            if j < n and raw_text[j] == "\n":
                blank_line = True

            if not blank_line and norm_chars:
                prev_ch = norm_chars[-1]
                _, nxt_ch = _next_non_space(raw_text, i + 1)
                # 中文行尾无句末标点且下一行首字符为中文/中文引号 -> 直接拼接
                if _is_cjk(prev_ch) and prev_ch not in _ZH_SENTENCE_END and _is_cjk_joinable(nxt_ch):
                    i += 1
                    continue

            if norm_chars and norm_chars[-1] != " ":
                norm_chars.append(" ")
                index_map.append(i)
            i += 1
            continue

        # 连续空白：中文字符之间的排版空白直接去除，其余折叠为单空格
        if ch in " \t\u00a0\u3000":
            if norm_chars and norm_chars[-1] != " ":
                _, nxt_ch = _next_non_space(raw_text, i + 1)
                if _is_cjk(norm_chars[-1]) and _is_cjk_joinable(nxt_ch):
                    i += 1
                    continue
                norm_chars.append(" ")
                index_map.append(i)
            i += 1
            continue

        # NFKC + 标点统一
        nfkc = unicodedata.normalize("NFKC", ch)
        for out_ch in nfkc:
            mapped = _PUNCT_TRANSLATE.get(out_ch, out_ch)
            norm_chars.append(mapped)
            index_map.append(i)
        i += 1

    # 去除末尾多余空格
    while norm_chars and norm_chars[-1] == " ":
        norm_chars.pop()
        index_map.pop()

    return "".join(norm_chars), index_map


def normalize_text(text: str) -> str:
    """仅返回归一化后的文本。"""
    norm_text, _ = normalize_with_map(text)
    return norm_text


def map_norm_span_to_raw(
    start: int,
    end: int,
    index_map: list[int],
    raw_len: int,
) -> tuple[int, int]:
    """将归一化文本的 [start, end) 区间映射回 raw_text 的 [raw_start, raw_end)。"""
    if not index_map or start >= len(index_map) or end <= start:
        return (0, 0)
    clamped_start = max(0, min(start, len(index_map) - 1))
    clamped_last = max(clamped_start, min(end - 1, len(index_map) - 1))
    raw_start = index_map[clamped_start]
    raw_end = min(raw_len, index_map[clamped_last] + 1)
    return (raw_start, raw_end)
