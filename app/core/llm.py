"""统一 LLM 客户端（成员乙，实现 ``LLMClient``）。

职责：
- 封装 DeepSeek 的 OpenAI 兼容接口，强制 JSON 输出（``response_format=json_object``）；
- 超时/网络抖动/非法 JSON 自动重试 **1 次**，仍失败抛 ``LLMError``；
- 每次调用写入 JSONL Trace（模块、Prompt 版本、输入哈希、耗时、token、估算成本）；
- 提供 ``MockLLM`` 离线模式，无 API Key 时也能跑通建库/出题链路。

``build_llm_client()`` 是甲、丙获取客户端的统一入口，不要各自 new HTTP 客户端。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Protocol

import httpx

from app.core.budget import PromptBudget, request_metadata
from app.core.ids import new_run_id
from app.core.schemas import TraceRecord
from app.core.trace import JsonlTraceLogger, NullTraceLogger, utcnow

logger = logging.getLogger(__name__)

ModuleName = Literal["A1", "A2", "A2_check", "A3", "A4"]

#: 估算成本（元 / 1K tokens），仅用于 Trace 记录，不影响业务
DEFAULT_COST_PER_1K_TOKENS = 0.002

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMError(RuntimeError):
    """模型调用最终失败（已耗尽重试）。"""


class PermanentLLMError(LLMError):
    """鉴权、参数等永久失败，业务层不得再次请求。"""


class _RetryableError(Exception):
    """可重试的临时故障：超时、连接错误、5xx/429、非法 JSON。"""


def parse_json_object(text: str) -> dict:
    """把模型返回的文本解析为 dict；数组包成 ``{"items": [...]}``。

    兼容模型偶尔输出的 Markdown 代码围栏与前后说明文字。
    """
    cleaned = _FENCE_RE.sub("", (text or "").strip()).strip()
    if not cleaned:
        raise _RetryableError("模型返回空内容")
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        # 兜底：截取首个 { 或 [ 到最后一个 } 或 ]
        starts = [idx for idx in (cleaned.find("{"), cleaned.find("[")) if idx >= 0]
        if not starts:
            raise _RetryableError("模型返回内容不是 JSON")
        start = min(starts)
        end = max(cleaned.rfind("}"), cleaned.rfind("]"))
        if end <= start:
            raise _RetryableError("模型返回内容不是完整 JSON")
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise _RetryableError(f"JSON 解析失败：{exc}") from exc

    if isinstance(data, list):
        return {"items": data}
    if not isinstance(data, dict):
        raise _RetryableError(f"模型返回 JSON 根类型应为 object，实际为 {type(data).__name__}")
    return data


class GuardedClient:
    """每次业务调用前检查投放资格，真实客户端的内部重试也使用同一检查。"""

    def __init__(self, client, check: Callable[[], None]):
        self.client = client
        self.check = check

    def __getattr__(self, name):
        return getattr(self.client, name)

    def generate_json(self, **kwargs):
        self.check()
        if isinstance(self.client, DeepSeekClient):
            kwargs["before_retry"] = self.check
        return self.client.generate_json(**kwargs)


class DeepSeekClient:
    """DeepSeek JSON 模式客户端（线程安全：每次调用独立请求）。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout_s: float = 60.0,
        max_retries: int = 1,
        trace: Optional[Any] = None,
        http_client: Optional[httpx.Client] = None,
        sleep: Any = time.sleep,
        cost_per_1k_tokens: float = DEFAULT_COST_PER_1K_TOKENS,
        budget: Optional[PromptBudget] = None,
    ) -> None:
        if not api_key:
            raise LLMError("缺少 DEEPSEEK_API_KEY，无法调用 DeepSeek")
        self.budget = budget or PromptBudget()
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = min(1, max(0, max_retries))
        self.deadline = None
        self.trace = trace or NullTraceLogger()
        self.sleep = sleep
        self.cost_per_1k_tokens = cost_per_1k_tokens
        self._client = http_client or httpx.Client(
            base_url=self.base_url, timeout=httpx.Timeout(timeout_s)
        )

    # -- 协议方法 -----------------------------------------------------------
    def generate_json(
        self,
        *,
        module: ModuleName,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
        before_retry: Optional[Callable[[], None]] = None,
    ) -> dict:
        run_id = run_id or new_run_id("llm")
        input_hash = _hash_input(module, prompt_version, system_prompt, user_prompt)
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "stream": False,
            "max_tokens": self.budget.output_reserve,
        }
        self.budget.require(system_prompt, user_prompt, metadata=request_metadata(self, temperature))

        attempts = self.max_retries + 1
        last_error: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            if attempt > 1 and before_retry is not None:
                before_retry()
            started = time.perf_counter()
            try:
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise PermanentLLMError("本次在线请求预算已用完")
                data = self._post(payload)
                content = _extract_content(data)
                parsed = parse_json_object(content)
                self._trace(
                    run_id=run_id,
                    module=module,
                    prompt_version=prompt_version,
                    input_hash=input_hash,
                    output=parsed,
                    validation="ok",
                    started=started,
                    tokens=_extract_tokens(data),
                )
                return parsed
            except (_RetryableError, httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                retryable = True
            except _NonRetryable as exc:
                last_error = exc
                retryable = False
                self._trace(
                    run_id=run_id,
                    module=module,
                    prompt_version=prompt_version,
                    input_hash=input_hash,
                    output={"error": str(exc)},
                    validation="error",
                    started=started,
                )
                raise PermanentLLMError(str(exc)) from exc

            self._trace(
                run_id=run_id,
                module=module,
                prompt_version=prompt_version,
                input_hash=input_hash,
                output={"error": str(last_error)},
                validation="retry" if attempt < attempts else "error",
                started=started,
            )
            if retryable and attempt < attempts:
                logger.warning(
                    "LLM %s 第 %s 次调用失败，重试：%s", module, attempt, last_error
                )
                self.sleep(min(1.0, 0.2 * attempt))
                continue
            break

        raise LLMError(f"LLM 调用失败（module={module}）：{last_error}") from last_error

    def close(self) -> None:
        self._client.close()

    # -- 内部 ---------------------------------------------------------------
    def _post(self, payload: dict) -> dict:
        try:
            response = self._client.post(
                "/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=(self.timeout_s if self.deadline is None else
                         min(self.timeout_s, max(0.1, self.deadline - time.monotonic()))),
            )
        except (httpx.TimeoutException, httpx.TransportError):
            raise
        if response.status_code >= 500 or response.status_code == 429:
            raise _RetryableError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise _NonRetryable(f"HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise _RetryableError(f"响应不是 JSON：{exc}") from exc

    def _trace(
        self,
        *,
        run_id: str,
        module: str,
        prompt_version: str,
        input_hash: str,
        output: dict,
        validation: str,
        started: float,
        tokens: int = 0,
    ) -> None:
        latency_ms = (time.perf_counter() - started) * 1000
        record = TraceRecord(
            run_id=run_id,
            step=self.trace.next_step(run_id),
            module=f"LLM:{module}",
            input_hash=input_hash,
            prompt_version=prompt_version,
            output=_trim_output(output),
            validation=validation,
            latency_ms=round(latency_ms, 2),
            tokens=tokens,
            cost=round(tokens / 1000 * self.cost_per_1k_tokens, 6),
            created_at=utcnow(),
        )
        self.trace.log(record)


class _NonRetryable(Exception):
    """4xx（鉴权、参数错误）不重试。"""


def _extract_content(data: dict) -> str:
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise _RetryableError(f"响应缺少 choices[0].message.content：{data}") from exc


def _extract_tokens(data: dict) -> int:
    usage = data.get("usage") or {}
    value = usage.get("total_tokens", 0)
    return int(value) if isinstance(value, (int, float)) else 0


def _hash_input(module: str, prompt_version: str, system_prompt: str, user_prompt: str) -> str:
    raw = f"{module}\n{prompt_version}\n{system_prompt}\n{user_prompt}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _trim_output(output: dict, limit: int = 8000) -> dict:
    """Trace 里避免单个响应过大；超出部分用摘要占位。"""
    dumped = json.dumps(output, ensure_ascii=False, default=str)
    if len(dumped) <= limit:
        return output
    return {"_truncated": True, "_preview": dumped[:limit]}


# ---------------------------------------------------------------------------
# Mock 模式
# ---------------------------------------------------------------------------

_DEFAULT_MOCK_RESPONSES: dict[str, dict] = {
    "A1": {"items": []},
    "A2": {"questions": []},
    "A2_check": {"pass": True, "defects": [], "fix_hint": ""},
    "A3": {
        "misconception": "",
        "why_wrong": "",
        "contrast": "",
        "hint": "",
    },
    "A4": {"narrative_md": ""},
}


class MockLLM:
    """离线 Mock：按模块返回预置 JSON，不访问网络。

    默认返回空结果（让上层走重试/待复核分支）。联调演示时可通过
    ``responses={"A2": {...}}`` 注入固定题目，配合单测或种子数据使用。
    """

    def __init__(
        self,
        responses: Optional[dict[str, Any]] = None,
        *,
        trace: Optional[Any] = None,
        budget: Optional[PromptBudget] = None,
    ) -> None:
        self.budget = budget or PromptBudget()
        self.responses = {**_DEFAULT_MOCK_RESPONSES, **(responses or {})}
        self.trace = trace or NullTraceLogger()
        self.calls: list[dict[str, Any]] = []

    def generate_json(
        self,
        *,
        module: ModuleName,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
    ) -> dict:
        self.budget.require(system_prompt, user_prompt, metadata=request_metadata(self, temperature))
        run_id = run_id or new_run_id("mock")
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
        record = TraceRecord(
            run_id=run_id,
            step=self.trace.next_step(run_id),
            module=f"LLM:{module}",
            input_hash=_hash_input(module, prompt_version, system_prompt, user_prompt),
            prompt_version=prompt_version,
            output=_trim_output(self.responses.get(module, {})),
            validation="mock",
            latency_ms=0.0,
            tokens=0,
            cost=0.0,
            created_at=utcnow(),
        )
        self.trace.log(record)
        return copy.deepcopy(self.responses.get(module, {}))


# ---------------------------------------------------------------------------
# 工厂（甲、丙统一入口）
# ---------------------------------------------------------------------------


def _setting(name: str, default: Any = None) -> Any:
    try:
        from django.conf import settings

        if settings.configured:
            return getattr(settings, name, default)
    except Exception:  # pragma: no cover - 非 Django 进程
        pass
    return default


def build_llm_client(
    *,
    trace: Optional[Any] = None,
    api_key: Optional[str] = None,
    mode: Optional[str] = None,
) -> Any:
    """按环境返回真实客户端或 Mock。

    优先级：显式参数 > 环境变量 > Django settings > 默认值。
    ``LLM_MODE=auto``（默认）时有 Key 走 API、无 Key 明确降级为 Mock 并告警。
    """
    mode = (mode or os.environ.get("LLM_MODE") or _setting("LLM_MODE", "auto")).lower()
    api_key = api_key or os.environ.get("DEEPSEEK_API_KEY") or _setting("DEEPSEEK_API_KEY", "")
    trace = trace or build_trace()

    if mode == "mock":
        logger.info("LLM 运行在 Mock 模式（LLM_MODE=mock）")
        return MockLLM(trace=trace)
    if not api_key.strip() or api_key.strip() == "sk-replace-me":
        if mode == "api":
            raise PermanentLLMError("LLM_MODE=api 但缺少 DEEPSEEK_API_KEY")
        logger.warning("未配置 DEEPSEEK_API_KEY，自动降级为 MockLLM（仅供联调）")
        return MockLLM(trace=trace)

    return DeepSeekClient(
        api_key=api_key,
        base_url=os.environ.get("DEEPSEEK_BASE_URL")
        or _setting("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        model=os.environ.get("DEEPSEEK_MODEL") or _setting("DEEPSEEK_MODEL", "deepseek-chat"),
        timeout_s=float(
            os.environ.get("LLM_TIMEOUT_S") or _setting("LLM_TIMEOUT_S", 60)
        ),
        max_retries=int(
            os.environ.get("LLM_MAX_RETRIES") or _setting("LLM_MAX_RETRIES", 1)
        ),
        trace=trace,
    )


def build_trace() -> JsonlTraceLogger:
    """按设置创建 Trace（缺失目录时自动创建）。"""
    try:
        from django.conf import settings

        base = Path(getattr(settings, "TRACE_DIR", "data/trace"))
    except Exception:  # pragma: no cover
        base = Path("data/trace")
    return JsonlTraceLogger(base / "trace.jsonl")


class LLMClientProtocol(Protocol):
    """仅用于类型说明；业务代码请依赖 ``app.core.interfaces.LLMClient``。"""

    def generate_json(
        self,
        *,
        module: ModuleName,
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        run_id: Optional[str] = None,
    ) -> dict: ...
