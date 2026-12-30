"""测试辅助：可编排的 Mock LLM 与题目 JSON 构造器。"""

from __future__ import annotations

import copy
from typing import Any, Optional

FIXTURE_QUOTE = "模型在训练集上误差很低、在验证集上误差明显升高，称为过拟合。"


class ScriptedLLM:
    """按脚本依次返回响应；供 A2/校验器单测使用。"""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def generate_json(
        self,
        *,
        module: str,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
    ) -> dict:
        self.calls.append(
            {
                "module": module,
                "prompt_version": prompt_version,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "temperature": temperature,
                "run_id": run_id,
            }
        )
        if not self.script:
            raise AssertionError("ScriptedLLM 脚本已耗尽，用例应提供足够响应")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item)


def question_payload(
    *,
    stem: str = "某模型训练准确率 99%，验证准确率 62%。下列判断最恰当的是？",
    quote: str = FIXTURE_QUOTE,
    answer: str = "A",
    difficulty: float = 0.55,
    missing_why_wrong: bool = False,
) -> dict:
    """构造 A2 模型输出的题目 JSON（evidence 只给 quote，偏移由定位器算）。"""
    options = [
        {"id": "A", "text": "存在明显过拟合", "why_wrong": None},
        {
            "id": "B",
            "text": "模型太简单，欠拟合",
            "why_wrong": None if missing_why_wrong else "把验证差误读成模型容量不足",
        },
        {
            "id": "C",
            "text": "训练准确率高说明模型很好",
            "why_wrong": "只看训练指标，忽略验证指标",
        },
        {
            "id": "D",
            "text": "数据存在噪声，与模型无关",
            "why_wrong": "噪声只是可能原因，不能由该现象直接推出",
        },
    ]
    return {
        "stem": stem,
        "options": options,
        "answer": answer,
        "evidence_quote": quote,
        "difficulty": difficulty,
    }


def generation_response(*questions: dict) -> dict:
    return {"questions": list(questions)}


def variant_response(question: dict, *, original_q_id: str, axis: str) -> dict:
    return {
        "question": question,
        "variant_of": original_q_id,
        "variant_axis": axis,
    }


def post_and_wait(client, url, *args, **kwargs):
    """Exercise both HTTP requests around one real local queue consumer."""
    from app.ui import student
    from app.worker.online import run_once

    response = client.post(url, *args, **kwargs)
    if response.status_code != 202:
        return response
    assert "生成中" in response.content.decode()
    assert run_once(service=student.submission_orchestrator)
    return client.get(response["Location"], HTTP_HX_REQUEST=kwargs.get("HTTP_HX_REQUEST", "false"))
