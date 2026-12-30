"""文档解析器与文档树切分单元测试（不依赖外部私有课件即可在任何环境运行）。"""

from __future__ import annotations

from pathlib import Path

from pptx import Presentation
from pptx.util import Inches

from app.core.anchors import locate_quote
from app.parsers.doctree import DefaultDocumentParser, parse_document
from app.parsers.pdf import _is_garbled_text


def _create_sample_pptx(path: Path) -> None:
    prs = Presentation()
    blank_layout = prs.slide_layouts[1]  # Title and Content

    # Slide 1: 含标题、多段要点与重复页脚
    s1 = prs.slides.add_slide(blank_layout)
    s1.shapes.title.text = "过拟合与泛化"
    tf = s1.placeholders[1].text_frame
    tf.text = "训练误差低、验证误差高称为过拟合。"
    p2 = tf.add_paragraph()
    p2.text = "验证集用于评估模型的泛化能力。"
    footer1 = s1.shapes.add_textbox(Inches(0.5), Inches(6.8), Inches(4), Inches(0.4))
    footer1.text_frame.text = "版权所有 仅限教学"

    # Slide 2: 同章节续页 + 表格
    s2 = prs.slides.add_slide(blank_layout)
    s2.shapes.title.text = "过拟合与泛化"
    table_shape = s2.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(6), Inches(1.5))
    table = table_shape.table
    table.cell(0, 0).text = "现象"
    table.cell(0, 1).text = "对策"
    table.cell(1, 0).text = "过拟合"
    table.cell(1, 1).text = "增加正则化或数据增强"
    footer2 = s2.shapes.add_textbox(Inches(0.5), Inches(6.8), Inches(4), Inches(0.4))
    footer2.text_frame.text = "版权所有 仅限教学"

    # Slide 3: 新章节 + 重复页脚（触发 3 页页脚去重）
    s3 = prs.slides.add_slide(blank_layout)
    s3.shapes.title.text = "正则化方法"
    s3.placeholders[1].text_frame.text = "L2 正则化在损失函数中加入权重平方和惩罚项。"
    footer3 = s3.shapes.add_textbox(Inches(0.5), Inches(6.8), Inches(4), Inches(0.4))
    footer3.text_frame.text = "版权所有 仅限教学"

    prs.save(str(path))


def test_pptx_parser_extracts_tables_merges_sections_and_strips_footer(tmp_path: Path) -> None:
    pptx_file = tmp_path / "demo.pptx"
    _create_sample_pptx(pptx_file)

    parser = DefaultDocumentParser()
    chunks, report = parser.parse_document(str(pptx_file), "pptx", "doc_demo")

    assert report.total_pages == 3
    assert report.file_type == "pptx"
    # Slide 1 和 Slide 2 同标题，应合并为同一个 SectionChunk
    assert len(chunks) == 2
    assert chunks[0].section_path == "过拟合与泛化"
    assert chunks[0].pages == [1, 2]
    assert chunks[1].section_path == "正则化方法"
    assert chunks[1].pages == [3]

    all_blocks = [b for c in chunks for b in c.blocks]
    joined_all = "\n".join(b.norm_text for b in all_blocks)

    # 重复页脚应被自动剔除
    assert "版权所有 仅限教学" not in joined_all
    # 表格内容应被提取
    assert "增加正则化或数据增强" in joined_all
    # 段落要点之间保留空格不粘连
    assert "过拟合。 验证集用于评估" in joined_all or "过拟合。验证集" not in joined_all

    # 端到端引文定位校验
    anchor = locate_quote("增加正则化或数据增强", all_blocks)
    assert anchor is not None
    assert anchor.page == 2
    assert anchor.is_student_ready


def test_parse_document_rejects_unsupported_type(tmp_path: Path) -> None:
    try:
        parse_document(str(tmp_path / "a.doc"), "doc", "doc_bad")  # type: ignore[arg-type]
    except ValueError as exc:
        assert "不支持的文件类型" in str(exc)
    else:
        raise AssertionError("应抛出 ValueError")


def test_pdf_garbled_text_detector() -> None:
    assert _is_garbled_text('!"#$%&\'(')
    assert _is_garbled_text('02:"""$7< 02:"""!=7!')
    assert not _is_garbled_text("START: MOV AX, DATA ;DATA 送 AX")
    assert not _is_garbled_text("MOV AX, [BX+SI+10H]")
    assert not _is_garbled_text("汇编语言：对机器指令中的操作码用助记符描述。")


def test_scanned_pdf_optional_ocr(tmp_path, monkeypatch):
    from PIL import Image
    from app.parsers import pdf

    path = tmp_path / "scan.pdf"
    Image.new("RGB", (100, 100), "white").save(path)
    monkeypatch.delenv("COURSEWARE_OCR_BIN", raising=False)
    blocks, report = pdf.parse_pdf_blocks(str(path), "scan")
    assert not blocks and report.needs_ocr_pages == [1]

    monkeypatch.setenv("COURSEWARE_OCR_BIN", "missing-ocr-binary")
    blocks, report = pdf.parse_pdf_blocks(str(path), "scan")
    assert not blocks and report.needs_ocr_pages == [1]

    text = "这是用于验证扫描页识别的样本文字。"
    monkeypatch.setattr(pdf, "_ocr_page", lambda page, binary: text)
    blocks, report = pdf.parse_pdf_blocks(str(path), "scan")
    assert not report.needs_ocr_pages
    assert [(b.page, b.raw_text) for b in blocks] == [(1, text)]
    assert any("OCR" in msg for msg in report.warnings)
