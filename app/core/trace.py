"""JSONL 运行轨迹记录器（成员乙，实现 ``TraceLogger``）。

每条 LLM 调用、每次校验结果都追加一行 JSONL（《项目概述》§9.3），字段与
``schemas.TraceRecord`` 一致。写入使用线程锁 + 追加模式，保证建库 Worker 多线程
并发时不会写坏行；按天分文件，便于归档与回放。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.core.ids import new_run_id
from app.core.schemas import TraceRecord


class JsonlTraceLogger:
    """把 ``TraceRecord`` 追加写入 JSONL 文件。"""

    def __init__(self, path: str | Path, *, enabled: bool = True) -> None:
        self.path = Path(path)
        self.enabled = enabled
        self._lock = threading.Lock()
        self._steps: dict[str, int] = {}

    # -- TraceLogger 协议 ---------------------------------------------------
    def log(self, record: TraceRecord) -> None:
        if not self.enabled:
            return
        payload = record.model_dump(mode="json")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")

    # -- 便捷方法 -----------------------------------------------------------
    def next_step(self, run_id: str) -> int:
        with self._lock:
            step = self._steps.get(run_id, 0) + 1
            self._steps[run_id] = step
            return step

    def new_run_id(self, prefix: str = "run") -> str:
        return new_run_id(prefix)

    def read_records(self) -> list[dict]:
        """调试/测试用：读取当前文件所有记录。"""
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]


class NullTraceLogger:
    """关闭 Trace 时的空实现（Worker 单测可注入）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._steps: dict[str, int] = {}

    def log(self, record: TraceRecord) -> None:  # noqa: ARG002
        return None

    def next_step(self, run_id: str) -> int:
        with self._lock:
            step = self._steps.get(run_id, 0) + 1
            self._steps[run_id] = step
            return step

    def new_run_id(self, prefix: str = "run") -> str:
        return new_run_id(prefix)


class InMemoryTraceLogger:
    """测试用：记录保存在内存列表，不落盘。"""

    def __init__(self) -> None:
        self.records: list[TraceRecord] = []
        self._steps: dict[str, int] = {}
        self._lock = threading.Lock()

    def log(self, record: TraceRecord) -> None:
        with self._lock:
            self.records.append(record)

    def next_step(self, run_id: str) -> int:
        with self._lock:
            step = self._steps.get(run_id, 0) + 1
            self._steps[run_id] = step
            return step

    def new_run_id(self, prefix: str = "run") -> str:
        return new_run_id(prefix)


def build_trace_logger(path: Optional[str | Path] = None) -> JsonlTraceLogger:
    """按设置创建按天分文件的 Trace 记录器（延迟读取 Django 设置）。"""
    if path is None:
        try:
            from django.conf import settings

            base = Path(getattr(settings, "TRACE_DIR", "data/trace"))
        except Exception:  # pragma: no cover - 非 Django 环境（Worker 单测）
            base = Path("data/trace")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = base / f"trace-{stamp}.jsonl"
    return JsonlTraceLogger(path)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
