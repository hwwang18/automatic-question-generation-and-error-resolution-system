"""成员甲全模块刁钻边界与对抗性测试用例（并发、脏数据、安全、合并单元格、异常恢复）。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import pytest
from pptx import Presentation
from pptx.util import Inches

from app.core.anchors import DefaultAnchorLocator, locate_quote
from app.core.interfaces import AnchorLocator, LLMClient
from app.core.schemas import (
    Anchor,
    KnowledgePoint,
    Option,
    ParsedBlock,
    Question,
    SectionChunk,
    UserAccount,
    VariantAxis,
    Classroom,
)
from app.modules.extractor import extract_knowledge_points
from app.parsers.doctree import build_section_chunks, parse_document
from app.parsers.normalize import map_norm_span_to_raw, normalize_with_map
from app.parsers.pdf import _is_garbled_text
from app.ui.teacher import (
    MAX_UPLOAD_BYTES,
    UploadValidationError,
    save_private_upload,
    validate_upload_file,
)
from app.worker.runner import BuildJobTask, CourseBuildWorker, InMemoryBuildJobStore


# ---------------------------------------------------------------------------
# 1. 归一化 & 引文定位刁钻用例
# ---------------------------------------------------------------------------


def test_nfkc_ligature_expansion_preserves_index_map() -> None:
    """NFKC 将单个连字字符 'ﬁ' 展开为 'fi'（1->2）时，index_map 长度与反查必须严格一致。"""
    raw = "关于 overﬁtting（过拟合）的公式：F1＝2PR/(P＋R)"
    norm, idx_map = normalize_with_map(raw)
    assert "overfitting" in norm
    assert "F1=2PR/(P+R)" in norm
    assert len(norm) == len(idx_map)

    pos = norm.find("overfitting")
    rs, re_ = map_norm_span_to_raw(pos, pos + len("overfitting"), idx_map, len(raw))
    assert raw[rs:re_] == "overﬁtting"


def test_locate_quote_rejects_empty_and_whitespace() -> None:
    blk = ParsedBlock(
        document_id="doc_1",
        page=1,
        block_id="p1-b1",
        section_path="S1",
        raw_text="有效正文内容",
        norm_text="有效正文内容",
        index_map=[0, 1, 2, 3, 4, 5],
    )
    assert locate_quote("", [blk]) is None
    assert locate_quote("   \n\t  ", [blk]) is None
    assert locate_quote("有效正文", []) is None


def test_cross_block_never_joins_different_documents() -> None:
    """方案 B 跨块拼接绝不能把两份不同 document_id 的 block 拼在一起。"""
    b1 = ParsedBlock(
        document_id="doc_A",
        page=1,
        block_id="p1-b1",
        section_path="S1",
        raw_text="编译原理研究",
        norm_text="编译原理研究",
        index_map=list(range(6)),
    )
    b2 = ParsedBlock(
        document_id="doc_B",
        page=1,
        block_id="p1-b1",
        section_path="S1",
        raw_text="词法分析与语法分析。",
        norm_text="词法分析与语法分析。",
        index_map=list(range(10)),
    )
    assert locate_quote("编译原理研究词法分析与语法分析。", [b1, b2]) is None


def test_pdf_garbled_detector_does_not_kill_normal_c_or_asm_code() -> None:
    """确保正常 C/汇编/公式代码不会被误判为 PDF 字体乱码。"""
    assert not _is_garbled_text("#define MAX_SIZE 1024")
    assert not _is_garbled_text("if (a != 0 && b == 1) return a + b;")
    assert not _is_garbled_text("MOV AX, [BX+SI+08H] ; load word")
    assert not _is_garbled_text("printf(\"hello %d\\n\", x);")
    # 真字体 CMap 缺失乱码必须命中
    assert _is_garbled_text('!"#$%&\'()*+,')
    assert _is_garbled_text('02:"""$7< 02:"""!=7! !##"""!=7$')


# ---------------------------------------------------------------------------
# 2. PPTX 合并单元格、空页与超长切分刁钻用例
# ---------------------------------------------------------------------------


def test_pptx_merged_table_cells_not_duplicated_and_empty_slide_skipped(tmp_path: Path) -> None:
    prs = Presentation()
    # Slide 1: 含合并单元格的表格
    s1 = prs.slides.add_slide(prs.slide_layouts[5])  # Blank-like with title
    if s1.shapes.title:
        s1.shapes.title.text = "指令对比"
    tbl_shape = s1.shapes.add_table(2, 3, Inches(0.5), Inches(1.5), Inches(8), Inches(2))
    tbl = tbl_shape.table
    tbl.cell(0, 0).merge(tbl.cell(0, 1))
    tbl.cell(0, 0).text = "合并表头"
    tbl.cell(0, 2).text = "说明"
    tbl.cell(1, 0).text = "MOV"
    tbl.cell(1, 1).text = "数据传送"
    tbl.cell(1, 2).text = "不影响标志位"

    # Slide 2: 纯空白页
    prs.slides.add_slide(prs.slide_layouts[6])

    # Slide 3: 致谢页
    s3 = prs.slides.add_slide(prs.slide_layouts[1])
    s3.shapes.title.text = "Thank You"
    s3.placeholders[1].text_frame.text = "欢迎提问"

    pptx_path = tmp_path / "tricky.pptx"
    prs.save(str(pptx_path))

    chunks, report = parse_document(str(pptx_path), "pptx", "doc_tricky")
    assert report.total_pages == 3
    assert 2 in report.skipped_pages
    assert 3 in report.skipped_pages

    all_text = "\n".join(b.norm_text for c in chunks for b in c.blocks)
    # 合并单元格“合并表头”只能出现 1 次，绝不能重复 2 次
    assert all_text.count("合并表头") == 1
    assert "不影响标志位" in all_text


def test_doctree_splits_oversized_section_without_losing_blocks() -> None:
    blocks = []
    for i in range(6):
        raw = f"第{i + 1}段内容：" + ("测试命题文本" * 80)  # 每块约 486 字
        norm, idx_map = normalize_with_map(raw)
        blocks.append(
            ParsedBlock(
                document_id="doc_big",
                page=i + 1,
                block_id=f"p{i + 1}-b1",
                section_path="超长章节",
                raw_text=raw,
                norm_text=norm,
                index_map=idx_map,
            )
        )
    chunks = build_section_chunks(blocks, "doc_big", max_chunk_chars=1200)
    assert len(chunks) >= 3
    assert all(c.section_path == "超长章节" for c in chunks)
    # 零丢块校验
    recovered_ids = [b.block_id for c in chunks for b in c.blocks]
    assert recovered_ids == [b.block_id for b in blocks]


# ---------------------------------------------------------------------------
# 3. A1 抽取脏输出、并发顺序与全失败兜底
# ---------------------------------------------------------------------------


class _DirtyLLM:
    def generate_json(
        self,
        *,
        module: Literal["A1", "A2", "A2_check", "A3", "A4"],
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: str | None = None,
    ):
        # 故意返回裸 list + 非法 difficulty/kind + 缺失字段 + 同节重复条目
        return [
            {
                "title": "封装",
                "summary": "隐藏内部实现细节。",
                "quote": "封装是指隐藏对象的内部实现细节。",
                "difficulty": "not-a-float",
                "kind": "invalid_kind",
            },
            {
                "title": "封装",
                "summary": "隐藏内部实现细节。",
                "quote": "封装是指隐藏对象的内部实现细节。",
                "difficulty": 9.9,
                "kind": "definition",
            },
            {"title": "", "summary": "缺标题脏数据", "quote": "封装是指隐藏对象的内部实现细节。"},
        ]


def test_extractor_handles_dirty_llm_payload_and_same_section_duplicates() -> None:
    raw = "封装是指隐藏对象的内部实现细节。"
    norm, idx_map = normalize_with_map(raw)
    chunk = SectionChunk(
        document_id="doc_1",
        section_path="面向对象",
        pages=[1],
        blocks=[
            ParsedBlock(
                document_id="doc_1",
                page=1,
                block_id="p1-b1",
                section_path="面向对象",
                raw_text=raw,
                norm_text=norm,
                index_map=idx_map,
            )
        ],
    )
    kps, metrics = extract_knowledge_points(
        [chunk],
        course_id="c1",
        class_id="cls_1",
        llm=_DirtyLLM(),  # type: ignore[arg-type]
        locator=DefaultAnchorLocator(),
    )
    assert len(kps) == 1
    assert kps[0].difficulty == 0.5  # 非法字符串回退 0.5
    assert kps[0].kind is None       # 非法 kind 回退 None
    assert len(kps[0].sources) == 1  # 同块同区间去重，不堆叠重复 source
    assert metrics.exact_count == 2  # 两条候选均命中，但归并后只留 1 个 KP


def test_extractor_8_way_concurrency_preserves_deterministic_order() -> None:
    chunks = []
    for i in range(1, 9):
        raw = f"概念{i}的定义是用于验证并发顺序的第{i}条命题。"
        norm, idx_map = normalize_with_map(raw)
        chunks.append(
            SectionChunk(
                document_id="doc_conc",
                section_path=f"第{i}节",
                pages=[i],
                blocks=[
                    ParsedBlock(
                        document_id="doc_conc",
                        page=i,
                        block_id=f"p{i}-b1",
                        section_path=f"第{i}节",
                        raw_text=raw,
                        norm_text=norm,
                        index_map=idx_map,
                    )
                ],
            )
        )

    class _OrderedLLM:
        def generate_json(self, *, user_prompt: str, **kwargs) -> dict:
            for i in range(1, 9):
                if f"【章节】第{i}节" in user_prompt:
                    return {
                        "items": [
                            {
                                "title": f"概念{i}",
                                "summary": f"第{i}条命题摘要",
                                "quote": f"概念{i}的定义是用于验证并发顺序的第{i}条命题。",
                                "difficulty": 0.4,
                                "kind": "definition",
                            }
                        ]
                    }
            return {"items": []}

    kps, metrics = extract_knowledge_points(
        chunks,
        course_id="c1",
        class_id="cls_1",
        llm=_OrderedLLM(),  # type: ignore[arg-type]
        locator=DefaultAnchorLocator(),
        max_workers=8,
    )
    assert metrics.total_sections == 8
    assert [kp.kp_id for kp in kps] == [f"K{i:02d}" for i in range(1, 9)]
    assert [kp.title for kp in kps] == [f"概念{i}" for i in range(1, 9)]


# ---------------------------------------------------------------------------
# 4. Worker 异常隔离与质量守卫
# ---------------------------------------------------------------------------


class _EmptyAuthor:
    """模拟 A2 生成的全部题目都未通过校验（仅 needs_review，0 道 active）。"""

    def generate_questions_for_kp(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        *,
        n: int = 3,
        llm: LLMClient,
        locator: AnchorLocator,
        run_id: str | None = None,
    ) -> list[Question]:
        return [
            Question(
                q_id="Q-NR",
                kp_id=kp.kp_id,
                stem="未通过自动校验的题",
                options=[
                    Option(id="A", text="1", why_wrong=None),
                    Option(id="B", text="2", why_wrong="x"),
                    Option(id="C", text="3", why_wrong="x"),
                    Option(id="D", text="4", why_wrong="x"),
                ],
                answer="A",
                evidence=kp.primary_anchor,
                difficulty=0.5,
                status="needs_review",
            )
        ]

    def generate_variant(self, *args, **kwargs):
        return None


def test_worker_fails_cleanly_on_blank_pptx_and_continues_queue(tmp_path: Path) -> None:
    # 任务 1：纯空白 PPTX（无有效文本块）
    blank_pptx = tmp_path / "blank.pptx"
    prs_blank = Presentation()
    prs_blank.slides.add_slide(prs_blank.slide_layouts[6])
    prs_blank.save(str(blank_pptx))

    # 任务 2：正常 PPTX，但 A2 全部返回 needs_review（0 道可开放）
    normal_pptx = tmp_path / "normal.pptx"
    prs_norm = Presentation()
    s1 = prs_norm.slides.add_slide(prs_norm.slide_layouts[1])
    s1.shapes.title.text = "封装"
    s1.placeholders[1].text_frame.text = "封装是指隐藏对象的内部实现细节。"
    prs_norm.save(str(normal_pptx))

    store = InMemoryBuildJobStore()
    store.enqueue(
        BuildJobTask(
            job_id="j_blank",
            document_id="d_blank",
            class_id="cls_1",
            course_id="c1",
            file_path=str(blank_pptx),
            file_type="pptx",
        )
    )
    store.enqueue(
        BuildJobTask(
            job_id="j_noready",
            document_id="d_noready",
            class_id="cls_1",
            course_id="c1",
            file_path=str(normal_pptx),
            file_type="pptx",
        )
    )

    worker = CourseBuildWorker(
        store=store,
        llm=_DirtyLLM(),  # type: ignore[arg-type]
        author=_EmptyAuthor(),
        max_workers=2,
    )

    assert worker.run_once() is True
    assert store.jobs["j_blank"].status == "failed"
    assert "未提取到有效文本块" in store.jobs["j_blank"].error_message

    # 前一个任务失败绝不阻断后续任务
    assert worker.run_once() is True
    assert store.jobs["j_noready"].status == "failed"
    assert "未生成通过自动校验的可投放题目" in store.jobs["j_noready"].error_message
    assert "d_noready" not in store.questions_by_doc


# ---------------------------------------------------------------------------
# 5. 教师端上传安全边界（路径穿越、双扩展名、超大文件）
# ---------------------------------------------------------------------------


def test_upload_security_path_traversal_and_size_limits(tmp_path: Path) -> None:
    upload_root = tmp_path / "uploads"

    # 路径穿越攻击文件名必须被限制在 upload_root / class_id 目录内
    stored = save_private_upload(
        upload_root=upload_root,
        class_id="cls_01",
        course_id="c1",
        original_filename="../../etc/passwd.pptx",
        content=b"PK\x03\x04safe",
    )
    resolved_root = (upload_root / "cls_01").resolve()
    assert stored.storage_path.resolve().parent == resolved_root
    assert ".." not in stored.storage_path.name

    # 双扩展名欺骗
    with pytest.raises(UploadValidationError):
        validate_upload_file("course.pptx.exe", 100)
    with pytest.raises(UploadValidationError, match="另存为 .pptx"):
        validate_upload_file("course.pdf.ppt", 100)

    # 超过 50MB + 1 字节
    with pytest.raises(UploadValidationError, match="大小上限"):
        validate_upload_file("huge.pdf", MAX_UPLOAD_BYTES + 1)
