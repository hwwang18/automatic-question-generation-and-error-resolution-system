"""离线演示 Worker：在没有 DeepSeek Key 时用确定性规则模拟 LLM，验证上传→建库链路。

用法::

    python scripts/offline_demo_worker.py --job-id job_xxx
    python scripts/offline_demo_worker.py            # 消费队列中最早的一条

注意：
- 仅在本地测试/演示使用，结果写入 Trace 的 validation 为 ``mock``；
- 模型输出由规则生成，不代表真实 LLM 的题目质量；
- 真实 API 验收仍需配置 DEEPSEEK_API_KEY 后运行 ``python -m app.worker.runner``。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading
from pathlib import Path

import django

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from app.core.llm import MockLLM  # noqa: E402

_BLOCK_RE = re.compile(r"^\[第(\d+)页/([^\]]+)\]\s*(.*)$")
_SENTENCE_RE = re.compile(r"[^。！？!?\n]{6,}[。！？!?]?")
_QID_RE = re.compile(r'"q_id":\s*"([^"]+)"')


def _parse_blocks(user_prompt: str) -> list[tuple[int, str, str]]:
    """从 Prompt 的原文区（三引号之间）解析 [第N页/块] 行。"""
    parts = user_prompt.split('"""')
    text = parts[-2] if len(parts) >= 3 else user_prompt
    blocks: list[list] = []
    current: list | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = _BLOCK_RE.match(line)
        if match:
            current = [int(match.group(1)), match.group(2).strip(), match.group(3).strip()]
            blocks.append(current)
        elif line and current is not None:
            current[2] = f"{current[2]}\n{line}".strip()
    return [(page, block_id, content) for page, block_id, content in blocks]


def _sentences(blocks: list[tuple[int, str, str]]) -> list[tuple[int, str, str]]:
    found: list[tuple[int, str, str]] = []
    for page, block_id, content in blocks:
        for match in _SENTENCE_RE.finditer(content):
            sentence = match.group(0).strip().lstrip("•·-–— ").strip()
            if 8 <= len(sentence) <= 120 and sentence in content:
                found.append((page, block_id, sentence))
    return found


class HeuristicDemoLLM(MockLLM):
    """按 Prompt 中的原文生成合规的 A1/A2/A2_check 结构。"""

    def __init__(self, *, trace=None) -> None:
        super().__init__(trace=trace)
        self._lock = threading.Lock()
        self._seq = 0

    def generate_json(self, **kwargs):  # type: ignore[override]
        with self._lock:
            self._seq += 1
            response = self._respond(kwargs["module"], kwargs["prompt_version"], kwargs["user_prompt"])
            if response is not None:
                self.responses[kwargs["module"]] = response
            return super().generate_json(**kwargs)

    def _respond(self, module: str, prompt_version: str, user_prompt: str):
        if module == "A1":
            blocks = _parse_blocks(user_prompt)
            sentences = _sentences(blocks)
            if not sentences:
                return {"items": []}
            page, block_id, sentence = sentences[0]
            return {
                "items": [
                    {
                        "title": f"第{page}页要点 {block_id}",
                        "summary": sentence,
                        "quote": sentence,
                        "difficulty": 0.5,
                        "kind": "definition",
                    }
                ]
            }
        if module == "A2_check":
            return {"pass": True, "defects": [], "fix_hint": ""}
        if module == "A4":
            return {
                "narrative_md": (
                    "## 本次复盘\n\n"
                    "本轮练习的统计与薄弱知识点见上方表格。"
                    "（当前为离线 Mock 模式，正式报告需配置 DeepSeek API 后生成。）"
                )
            }
        if module != "A2":
            return None

        blocks = _parse_blocks(user_prompt)
        sentences = _sentences(blocks)
        if not sentences:
            return {"questions": []}
        title_match = re.search(r"目标知识点：(.+)", user_prompt)
        title = title_match.group(1).strip() if title_match else "当前知识点"
        difficulty_match = re.search(r"难度：([0-9.]+)", user_prompt)
        difficulty = float(difficulty_match.group(1)) if difficulty_match else 0.5

        is_variant = prompt_version.startswith("A2V") or "变式轴：" in user_prompt
        if is_variant:
            axis_match = re.search(r"变式轴：\s*(\w+)", user_prompt)
            axis = axis_match.group(1) if axis_match else "context"
            qid_match = _QID_RE.search(user_prompt)
            original_qid = qid_match.group(1) if qid_match else "original"
            page, block_id, sentence = sentences[self._seq % len(sentences)]
            question = self._question(
                title,
                sentence,
                difficulty,
                f"（变式{self._seq}·{axis}）关于「{title}」，下列说法正确的是？",
            )
            return {"question": question, "variant_of": original_qid, "variant_axis": axis}

        count_match = re.search(r"生成\s*(\d+)\s*道", user_prompt)
        count = max(1, int(count_match.group(1))) if count_match else 1
        questions = []
        for index in range(count):
            page, block_id, sentence = sentences[(self._seq + index) % len(sentences)]
            questions.append(
                self._question(
                    title,
                    sentence,
                    difficulty,
                    f"（{self._seq}-{index + 1}）关于「{title}」，下列说法与课件原文一致的是？",
                )
            )
        return {"questions": questions}

    @staticmethod
    def _question(title: str, sentence: str, difficulty: float, stem: str) -> dict:
        return {
            "stem": stem,
            "options": [
                {"id": "A", "text": sentence, "why_wrong": None},
                {
                    "id": "B",
                    "text": "该说法只适用于文本，不能推广到图像、音频或视频。",
                    "why_wrong": "把适用范围错误地缩小到单一媒体类型。",
                },
                {
                    "id": "C",
                    "text": "该说法意味着只要增加模型参数，效果就必然提升。",
                    "why_wrong": "把模型容量与效果简单等同，忽略过拟合与数据因素。",
                },
                {
                    "id": "D",
                    "text": "该说法与传统存储技术等价，与人工智能无关。",
                    "why_wrong": "混淆了智能媒体计算与存储技术。",
                },
            ],
            "answer": "A",
            "evidence_quote": sentence,
            "difficulty": difficulty,
        }


def _task_for_job(job_id: str):
    from django.db import transaction

    from app.db import models as db
    from app.worker.runner import BuildJobTask

    with transaction.atomic():
        row = (
            db.BuildJob.objects.select_related("document", "course")
            .filter(pk=job_id, status=db.BuildJobStatus.QUEUED)
            .first()
        )
        if row is None:
            raise SystemExit(f"任务 {job_id} 不存在或不是 queued 状态")
        row.status = db.BuildJobStatus.RUNNING
        row.progress_stage = "parsing"
        row.error_message = ""
        row.save(update_fields=["status", "progress_stage", "error_message", "updated_at"])
        return BuildJobTask(
            job_id=row.pk,
            document_id=row.document_id,
            class_id=row.classroom_id,
            course_id=row.course_id,
            file_path=row.document.stored_path,
            file_type=row.document.file_type,
            course_name=row.course.name,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="离线演示 Worker（规则模拟 LLM）")
    parser.add_argument("--job-id", help="只处理指定任务；不传则消费队列中最早一条")
    parser.add_argument("--max-workers", type=int, default=3)
    args = parser.parse_args()

    from app.core.llm import build_trace
    from app.worker.runner import build_default_worker, DjangoBuildJobStore

    trace = build_trace()
    worker = build_default_worker(llm=HeuristicDemoLLM(trace=trace), max_workers=args.max_workers)
    if args.job_id:
        task = _task_for_job(args.job_id)
        worker.process_task(task)
    else:
        worker.recover_interrupted_jobs()
        worker.run_once()


if __name__ == "__main__":
    main()
