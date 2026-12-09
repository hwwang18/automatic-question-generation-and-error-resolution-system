"""三级引文定位器与归一化映射单元测试。"""

from __future__ import annotations

from app.core.anchors import DefaultAnchorLocator, locate_quote
from app.core.schemas import ParsedBlock
from app.parsers.normalize import map_norm_span_to_raw, normalize_with_map


def _make_block(page: int, block_id: str, raw_text: str) -> ParsedBlock:
    norm_text, index_map = normalize_with_map(raw_text)
    return ParsedBlock(
        document_id="doc_01",
        page=page,
        block_id=block_id,
        section_path="第 1 章",
        raw_text=raw_text,
        norm_text=norm_text,
        index_map=index_map,
    )


def test_normalize_chinese_line_break_and_english_hyphen() -> None:
    raw = "模型在训练集上\n误差很低，发生 over-\nfitting 现象——称为“过拟合”。"
    norm, idx_map = normalize_with_map(raw)
    assert "训练集上误差很低" in norm
    assert "overfitting" in norm
    assert '称为"过拟合"' in norm
    assert len(norm) == len(idx_map)

    pos = norm.find("过拟合")
    raw_start, raw_end = map_norm_span_to_raw(pos, pos + 3, idx_map, len(raw))
    assert raw[raw_start:raw_end] == "过拟合"


def test_locate_exact() -> None:
    blk = _make_block(5, "p5-b1", "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。")
    anchor = locate_quote("在验证集上误差明显升高，称为过拟合", [blk])
    assert anchor is not None
    assert anchor.match == "exact"
    assert anchor.is_student_ready
    assert anchor.block_id == "p5-b1"
    assert blk.norm_text[anchor.start : anchor.end] == "在验证集上误差明显升高,称为过拟合" or (
        "过拟合" in blk.norm_text[anchor.start : anchor.end]
    )


def test_locate_normalized_across_broken_lines() -> None:
    blk = _make_block(5, "p5-b2", "软件工程强调\n“模块化”与   低耦合。")
    anchor = locate_quote('软件工程强调"模块化"与低耦合。', [blk])
    assert anchor is not None
    assert anchor.match == "normalized"
    assert anchor.is_student_ready


def test_locate_cross_block_plan_b() -> None:
    b1 = _make_block(5, "p5-b3", "敏捷开发的核心价值在于")
    b2 = _make_block(6, "p6-b1", "快速迭代与持续响应需求变化。")
    locator = DefaultAnchorLocator()
    anchor = locator.locate_quote("敏捷开发的核心价值在于快速迭代与持续响应需求变化。", [b1, b2])
    assert anchor is not None
    assert anchor.match == "normalized"
    assert anchor.is_student_ready
    assert anchor.page == 5
    assert anchor.block_id == "p5-b3"


def test_locate_fuzzy_is_not_student_ready() -> None:
    blk = _make_block(9, "p9-b1", "正则化通过在损失函数中加入模型复杂度惩罚项来抑制过拟合。")
    anchor = locate_quote("正则化通过在损失函数中加入复杂度惩罚项来抑制过拟合", [blk], fuzzy_threshold=0.80)
    assert anchor is not None
    assert anchor.match == "fuzzy"
    assert not anchor.is_student_ready


def test_locate_miss_returns_none() -> None:
    blk = _make_block(9, "p9-b1", "正则化通过在损失函数中加入模型复杂度惩罚项来抑制过拟合。")
    anchor = locate_quote("这是一段完全不存在于课件中的外部知识。", [blk])
    assert anchor is None
