"""[成员甲] 文档树构建、防跨页切断与统一文档解析入口（实现 DocumentParser）。

按 section_path 将 ParsedBlock 聚合为 SectionChunk：
- 同标题/续页自动合并到同一 SectionChunk，避免按页切分导致跨页命题断裂；
- 超长 section 按 block 边界切分，保留相同的 section_path 供 A1 作为章级上下文。
"""

from __future__ import annotations

from app.core.schemas import DocumentType, ParsedBlock, ParseReport, SectionChunk
from app.parsers.pdf import parse_pdf_blocks
from app.parsers.pptx import parse_pptx_blocks


def build_section_chunks(
    blocks: list[ParsedBlock],
    document_id: str,
    *,
    max_chunk_chars: int = 1800,
) -> list[SectionChunk]:
    """将有序 ParsedBlock 列表切分为 SectionChunk 列表。"""
    if not blocks:
        return []

    chunks: list[SectionChunk] = []
    cur_section = blocks[0].section_path or f"Page {blocks[0].page}"
    cur_blocks: list[ParsedBlock] = []
    cur_chars = 0

    def _flush() -> None:
        nonlocal cur_blocks, cur_chars
        if not cur_blocks:
            return
        pages = sorted({b.page for b in cur_blocks})
        chunks.append(
            SectionChunk(
                document_id=document_id,
                section_path=cur_section,
                pages=pages,
                blocks=cur_blocks,
            )
        )
        cur_blocks = []
        cur_chars = 0

    for blk in blocks:
        blk_section = blk.section_path or cur_section
        blk_len = len(blk.norm_text)

        # 切换到新章节，或当前 chunk 已超过字数上限 -> 切分
        if cur_blocks and (
            blk_section != cur_section or (cur_chars + blk_len > max_chunk_chars)
        ):
            _flush()
            cur_section = blk_section

        if not cur_blocks:
            cur_section = blk_section

        cur_blocks.append(blk)
        cur_chars += blk_len

    _flush()
    return chunks


class DefaultDocumentParser:
    """实现 app.core.interfaces.DocumentParser 协议的统一解析器。"""

    def __init__(self, *, max_chunk_chars: int = 1800) -> None:
        self.max_chunk_chars = max_chunk_chars

    def parse_document(
        self,
        file_path: str,
        file_type: DocumentType,
        document_id: str,
        *, cancelled=None,
    ) -> tuple[list[SectionChunk], ParseReport]:
        return parse_document(
            file_path,
            file_type,
            document_id,
            max_chunk_chars=self.max_chunk_chars,
            cancelled=cancelled,
        )


def parse_document(
    file_path: str,
    file_type: DocumentType,
    document_id: str,
    *,
    max_chunk_chars: int = 1800,
    cancelled=None,
) -> tuple[list[SectionChunk], ParseReport]:
    """统一解析入口：根据 file_type 分发给 PPTX 或 PDF 解析器并构建文档树。"""
    if file_type == "pptx":
        blocks, report = parse_pptx_blocks(file_path, document_id)
    elif file_type == "pdf":
        blocks, report = parse_pdf_blocks(file_path, document_id, cancelled=cancelled)
    else:
        raise ValueError(f"不支持的文件类型: {file_type}")

    chunks = build_section_chunks(blocks, document_id, max_chunk_chars=max_chunk_chars)
    return chunks, report
