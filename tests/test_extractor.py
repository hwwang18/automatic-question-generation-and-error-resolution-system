"""A1 知识点抽取模块独立单元测试（基于 Mock LLMClient，零外部网络依赖）。"""

from __future__ import annotations

from typing import Literal, Optional

from app.core.anchors import DefaultAnchorLocator
from app.core.schemas import ParsedBlock, SectionChunk
from app.modules.extractor import (
    DefaultKnowledgeExtractor,
    PROMPT_VERSION,
    RETRY_PROMPT_VERSION,
    extract_knowledge_points,
)
from app.parsers.normalize import normalize_with_map


def _chunk(page: int, block_id: str, section_path: str, raw_text: str) -> SectionChunk:
    norm_text, idx_map = normalize_with_map(raw_text)
    blk = ParsedBlock(
        document_id="doc_01",
        page=page,
        block_id=block_id,
        section_path=section_path,
        raw_text=raw_text,
        norm_text=norm_text,
        index_map=idx_map,
    )
    return SectionChunk(
        document_id="doc_01",
        section_path=section_path,
        pages=[page],
        blocks=[blk],
    )


class _StubLLMClient:
    """可编程 Mock LLM，用于验证首轮抽取、1 次重试与异常兜底。"""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def generate_json(
        self,
        *,
        module: Literal["A1", "A2", "A2_check", "A3", "A4"],
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
    ) -> dict:
        self.calls.append((module, prompt_version))
        return self._handler(prompt_version, user_prompt)


def test_extract_retry_dedup_and_confidence_upgrade() -> None:
    c1 = _chunk(
        5,
        "p5-b1",
        "3.2 过拟合",
        "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。",
    )
    c2 = _chunk(
        9,
        "p9-b1",
        "3.4 正则化",
        "正则化通过在损失函数中加入模型复杂度惩罚项来抑制过拟合。模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。",
    )
    c3 = _chunk(12, "p12-b1", "3.5 目录回顾", "本章总结与练习。")

    def handler(prompt_version: str, user_prompt: str) -> dict:
        if "3.2 过拟合" in user_prompt:
            if prompt_version == PROMPT_VERSION:
                # 故意返回一个 fuzzy 引文 + 一个完全编造的未命中引文（触发 1 次重试）
                return {
                    "items": [
                        {
                            "title": "过拟合",
                            "summary": "训练误差低、验证误差高。",
                            "quote": "模型在训练集上误差很低在验证集上误差明显升高，称为过拟合",
                            "difficulty": 0.55,
                            "kind": "definition",
                        },
                        {
                            "title": "欠拟合",
                            "summary": "训练与验证误差都高。",
                            "quote": "原文里根本没有这句话",
                            "difficulty": 0.4,
                            "kind": "definition",
                        },
                    ]
                }
            if prompt_version == RETRY_PROMPT_VERSION:
                # 重试仍找不到，返回空数组 -> 计入 failed_quote_count
                return {"items": []}

        if "3.4 正则化" in user_prompt:
            return {
                "items": [
                    {
                        "title": "正则化",
                        "summary": "在损失函数中加入复杂度惩罚项。",
                        "quote": "正则化通过在损失函数中加入模型复杂度惩罚项来抑制过拟合。",
                        "difficulty": 0.6,
                        "kind": "causal",
                    },
                    {
                        # 与第 5 页“过拟合”重复，且本次是 exact 匹配 -> 应合并并升级主锚点与置信度
                        "title": "过拟合",
                        "summary": "训练误差低而验证误差显著升高。",
                        "quote": "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。",
                        "difficulty": 0.55,
                        "kind": "definition",
                    },
                ]
            }

        return {"items": []}

    llm = _StubLLMClient(handler)
    locator = DefaultAnchorLocator()
    extractor = DefaultKnowledgeExtractor(max_workers=2, course_name="机器学习")

    kps, metrics = extractor.extract_knowledge_points(
        [c1, c2, c3],
        course_id="c1",
        class_id="cls_01",
        llm=llm,
        locator=locator,
    )

    # 覆盖率指标断言
    assert metrics.total_sections == 3
    assert metrics.sections_with_candidates == 2
    assert metrics.sections_without_candidates == 1
    assert metrics.sections_failed == 0
    assert metrics.failed_quote_count == 1
    assert metrics.exact_count == 2
    assert metrics.fuzzy_count == 1

    # 去重后应只剩 2 个知识点：过拟合（含第 5、9 页双出处）与正则化
    assert len(kps) == 2
    kp_by_title = {kp.title: kp for kp in kps}
    assert set(kp_by_title.keys()) == {"过拟合", "正则化"}

    overfit = kp_by_title["过拟合"]
    assert len(overfit.sources) == 2
    assert overfit.confidence == 1.0  # 从 fuzzy(0.6) 升级为 exact(1.0)
    assert overfit.status == "active"
    assert overfit.primary_anchor.page == 9
    assert overfit.also_on_pages == []  # fuzzy 页仅保留在诊断来源


def test_extract_retry_recovers_missed_quote_and_handles_section_error() -> None:
    c1 = _chunk(1, "p1-b1", "1.1 汇编语言", "汇编语言使用助记符表示机器指令的操作码。")
    c2 = _chunk(2, "p2-b1", "1.2 异常章节", "这一节模拟远端 API 报错。")

    def handler(prompt_version: str, user_prompt: str) -> dict:
        if "1.2 异常章节" in user_prompt:
            raise RuntimeError("DeepSeek API timeout")
        if prompt_version == PROMPT_VERSION:
            return {
                "items": [
                    {
                        "title": "助记符",
                        "summary": "用英文缩写表示操作码。",
                        "quote": "模型第一轮自己改写了一句不存在的话",
                        "difficulty": 0.3,
                        "kind": "definition",
                    }
                ]
            }
        # 重试后返回逐字原文，成功找回
        return {
            "items": [
                {
                    "title": "助记符",
                    "summary": "用英文缩写表示操作码。",
                    "quote": "汇编语言使用助记符表示机器指令的操作码。",
                    "difficulty": 0.3,
                    "kind": "definition",
                }
            ]
        }

    llm = _StubLLMClient(handler)
    kps, metrics = extract_knowledge_points(
        [c1, c2],
        course_id="c1",
        class_id="cls_01",
        llm=llm,
        locator=DefaultAnchorLocator(),
        max_workers=1,
    )

    assert metrics.sections_failed == 1
    assert metrics.sections_with_candidates == 1
    assert metrics.failed_quote_count == 0
    assert metrics.exact_count == 1
    assert len(kps) == 1
    assert kps[0].kp_id == "K01"
    assert kps[0].status == "active"
