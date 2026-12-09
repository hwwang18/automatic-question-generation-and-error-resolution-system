"""JSONL Trace 记录器单测。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from app.core.schemas import TraceRecord
from app.core.trace import InMemoryTraceLogger, JsonlTraceLogger, NullTraceLogger, utcnow


def _record(run_id: str, step: int, module: str = "LLM:A2") -> TraceRecord:
    return TraceRecord(
        run_id=run_id,
        step=step,
        module=module,
        input_hash="hash",
        prompt_version="A2_v1",
        output={"ok": True},
        validation="ok",
        latency_ms=12.5,
        tokens=34,
        cost=0.000068,
        created_at=utcnow(),
    )


def test_jsonl_roundtrip(tmp_path: Path) -> None:
    logger = JsonlTraceLogger(tmp_path / "trace.jsonl")
    logger.log(_record("r1", logger.next_step("r1")))
    logger.log(_record("r1", logger.next_step("r1"), module="validate:A2"))

    records = logger.read_records()
    assert [item["step"] for item in records] == [1, 2]
    assert records[0]["prompt_version"] == "A2_v1"
    assert records[0]["tokens"] == 34
    assert records[1]["module"] == "validate:A2"


def test_disabled_logger_writes_nothing(tmp_path: Path) -> None:
    logger = JsonlTraceLogger(tmp_path / "trace.jsonl", enabled=False)
    logger.log(_record("r1", 1))
    assert not (tmp_path / "trace.jsonl").exists()


def test_step_counter_is_per_run() -> None:
    logger = NullTraceLogger()
    assert logger.next_step("a") == 1
    assert logger.next_step("a") == 2
    assert logger.next_step("b") == 1


def test_concurrent_writes_keep_valid_json_lines(tmp_path: Path) -> None:
    logger = JsonlTraceLogger(tmp_path / "trace.jsonl")

    def worker(run_id: str) -> None:
        for _ in range(20):
            logger.log(_record(run_id, logger.next_step(run_id)))

    threads = [threading.Thread(target=worker, args=(f"r{i}",)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    records = logger.read_records()
    assert len(records) == 160
    for item in records:
        assert json.loads(json.dumps(item))["run_id"].startswith("r")


def test_in_memory_trace_records() -> None:
    logger = InMemoryTraceLogger()
    logger.log(_record("r", 1))
    assert len(logger.records) == 1
    assert logger.records[0].run_id == "r"
