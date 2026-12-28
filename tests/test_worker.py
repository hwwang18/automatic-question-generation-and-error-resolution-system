"""离线建库 Worker 独立单元测试（覆盖解析 -> A1 -> A2 并发 -> 原子开放、崩溃恢复与失败重试）。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

from pptx import Presentation

from app.core.interfaces import AnchorLocator, LLMClient
from app.core.schemas import KnowledgePoint, Option, ParsedBlock, Question, VariantAxis
from app.worker.runner import BuildJobTask, CourseBuildWorker, InMemoryBuildJobStore


def _make_demo_pptx(path: Path) -> None:
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "过拟合"
    s1.placeholders[1].text_frame.text = "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。"
    prs.save(str(path))


class _MockA1LLM:
    def generate_json(
        self,
        *,
        module: Literal["A1", "A2", "A2_check", "A3", "A4"],
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: str | None = None,
    ) -> dict:
        return {
            "items": [
                {
                    "title": "过拟合",
                    "summary": "训练误差低、验证误差高。",
                    "quote": "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。",
                    "difficulty": 0.5,
                    "kind": "definition",
                }
            ]
        }


class _MockAuthor:
    def __init__(self, *, fail_once: bool = False) -> None:
        self.fail_once = fail_once
        self.calls = 0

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
        self.calls += 1
        if self.fail_once and self.calls == 1:
            raise RuntimeError("模拟 A2 远端超时")
        return [
            Question(
                q_id=f"{kp.kp_id}-Q1",
                kp_id=kp.kp_id,
                stem="某模型训练误差很低、验证误差明显升高，最可能是？",
                options=[
                    Option(id="A", text="过拟合", why_wrong=None),
                    Option(id="B", text="欠拟合", why_wrong="与定义相反"),
                    Option(id="C", text="数据泄漏", why_wrong="题干未提及"),
                    Option(id="D", text="学习率过小", why_wrong="无法直接推出"),
                ],
                answer="A",
                evidence=kp.primary_anchor,
                difficulty=0.5,
                status="active",
            ),
            Question(
                q_id=f"{kp.kp_id}-Q2",
                kp_id=kp.kp_id,
                stem="待复核候选示例",
                options=[
                    Option(id="A", text="选项1", why_wrong=None),
                    Option(id="B", text="选项2", why_wrong="错"),
                    Option(id="C", text="选项3", why_wrong="错"),
                    Option(id="D", text="选项4", why_wrong="错"),
                ],
                answer="A",
                evidence=kp.primary_anchor,
                difficulty=0.5,
                status="needs_review",
            ),
        ]

    def generate_variant(
        self,
        kp: KnowledgePoint,
        source_blocks: list[ParsedBlock],
        original_question: Question,
        target_axis: VariantAxis,
        seen_stems: list[str],
        *,
        llm: LLMClient,
        locator: AnchorLocator,
    ) -> Optional[Question]:
        return None


def test_worker_end_to_end_and_crash_recovery(tmp_path: Path) -> None:
    pptx_path = tmp_path / "course.pptx"
    _make_demo_pptx(pptx_path)

    store = InMemoryBuildJobStore()
    # 模拟 1 个上次进程崩溃遗留的 running 任务
    stale_task = BuildJobTask(
        job_id="job_stale",
        document_id="doc_stale",
        class_id="cls_01",
        course_id="c1",
        file_path=str(pptx_path),
        file_type="pptx",
    )
    store.enqueue(stale_task, initial_status="running")

    # 模拟 1 个正常排队的任务
    normal_task = BuildJobTask(
        job_id="job_01",
        document_id="doc_01",
        class_id="cls_01",
        course_id="c1",
        file_path=str(pptx_path),
        file_type="pptx",
    )
    store.enqueue(normal_task, initial_status="queued")

    worker = CourseBuildWorker(
        store=store,
        llm=_MockA1LLM(),
        author=_MockAuthor(),
        max_workers=2,
    )

    # 1. 启动恢复
    assert worker.recover_interrupted_jobs() == 1
    assert store.jobs["job_stale"].status == "interrupted"

    # 2. 执行 queued 任务
    assert worker.run_once() is True
    job = store.jobs["job_01"]
    assert job.status == "succeeded"
    assert job.kp_count == 1
    assert job.active_question_count == 1
    assert job.needs_review_count == 1
    assert len(store.blocks_by_doc["doc_01"]) >= 1
    assert len(store.questions_by_doc["doc_01"]) == 2

    # 3. 队列空时返回 False
    assert worker.run_once() is False


def test_worker_failure_and_idempotent_retry(tmp_path: Path) -> None:
    pptx_path = tmp_path / "course.pptx"
    _make_demo_pptx(pptx_path)

    store = InMemoryBuildJobStore()
    task = BuildJobTask(
        job_id="job_retry",
        document_id="doc_retry",
        class_id="cls_01",
        course_id="c1",
        file_path=str(pptx_path),
        file_type="pptx",
    )
    store.enqueue(task)

    author = _MockAuthor(fail_once=True)
    worker = CourseBuildWorker(
        store=store,
        llm=_MockA1LLM(),
        author=author,
        max_workers=1,
    )

    # 首次执行因 A2 异常失败
    assert worker.run_once() is True
    assert store.jobs["job_retry"].status == "failed"
    assert "模拟 A2 远端超时" in store.jobs["job_retry"].error_message

    # 教师触发重试后再次执行成功，且不产生重复题目
    store.retry("job_retry")
    assert worker.run_once() is True
    assert store.jobs["job_retry"].status == "succeeded"
    assert len(store.questions_by_doc["doc_retry"]) == 2
