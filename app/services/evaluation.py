"""R5 评测服务：可复算指标、单遍事件回放、Trace 汇总与建库执行批次评测。

P0-03：所有比例都保留分子、分母、比例、状态；缺证据时明确给出缺失字段和
原因，不补零、不虚构早期执行批次。P2-04：事件按服务端主键顺序单遍扫描，
同一时间戳缺少主键时拒绝猜测顺序。
"""
from __future__ import annotations

import json
from pathlib import Path

STATES = ("PENDING", "RESOLVED", "STUBBORN", "BLOCKED")
TERMINAL_STATUSES = ("succeeded", "failed")
TRACE_METADATA_FIELDS = (
    "run_id",
    "module",
    "validation",
    "prompt_version",
    "input_hash",
    "tokens",
    "latency_ms",
    "created_at",
)


def _get(value, name, default=None):
    """同时兼容 dict 与带属性的对象（ORM 行、SimpleNamespace）。"""
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _bump(stats, key):
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


def ratio(numerator, denominator):
    """冻结的指标形状：分母为 0 或无分母时标为未评测。"""
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
        "status": "已评测" if denominator else "未评测",
    }


def missing_metric(fields, reason=""):
    """缺少证据时使用的指标形状，显式列出缺失字段与原因。"""
    if isinstance(fields, str):
        fields = [fields]
    return {
        "numerator": None,
        "denominator": None,
        "value": None,
        "status": "未评测",
        "missing_fields": list(fields or []),
        "reason": reason,
    }


def _apply_event(state, cycle, event):
    """按冻结的旧口径应用一条事件；非法链返回 None。"""
    kind = _get(event, "type")
    cycle_no = _get(event, "cycle_no")
    if kind == "OPEN" and state is None and cycle_no == 1:
        return "PENDING", 1
    if kind == "REOPEN" and state == "RESOLVED" and cycle_no == cycle + 1:
        return "PENDING", cycle_no
    if cycle_no != cycle:
        return None
    if kind == "SOURCE_ADDED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
        return state, cycle
    if kind == "VARIANT_WRONG" and state in ("PENDING", "BLOCKED"):
        return "PENDING", cycle
    if kind == "STUBBORN" and state in ("PENDING", "BLOCKED"):
        return "STUBBORN", cycle
    if kind == "BLOCKED" and state == "PENDING":
        return "BLOCKED", cycle
    if kind == "RESOLVED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
        return "RESOLVED", cycle
    if kind == "REVISIT_OK" and state == "RESOLVED":
        return state, cycle
    return None


def replay(events, *, stats=None):
    """按传入顺序（调用方按服务端 ID 排序）单遍回放事件链。

    同时间戳且没有主键时拒绝猜测顺序；有主键时以传入顺序为准，不按时间排序。
    stats 记录 events_scanned（扫描事件数）与 state_transitions（合法事件数）。
    """
    state, cycle, previous = None, None, None
    for event in events or []:
        _bump(stats, "events_scanned")
        at = _get(event, "at")
        if previous == at and not _get(event, "pk", None):
            return None, None
        previous = at
        result = _apply_event(state, cycle, event)
        if result is None:
            return None, None
        state, cycle = result
        _bump(stats, "state_transitions")
    return state, cycle


def analyze_item_events(events_by_item, *, stats=None):
    """一次扫描同时得到每个错题项的状态、周期与回访事件。

    回访以事件发生前的状态判定：仅当扫描前状态为 RESOLVED 且该事件关联的
    attempt 属于 review 分配时计入，从而排除顽固项再测。
    """
    results = {}
    for item_key, events in (events_by_item or {}).items():
        state, cycle, previous = None, None, None
        revisits = []
        for event in events or []:
            _bump(stats, "events_scanned")
            at = _get(event, "at")
            if previous == at and not _get(event, "pk", None):
                state, cycle = None, None
                break
            previous = at
            before = state
            result = _apply_event(state, cycle, event)
            if result is None:
                state, cycle = None, None
                break
            state, cycle = result
            _bump(stats, "state_transitions")
            if before == "RESOLVED":
                attempt = _get(event, "attempt", None)
                assignment = (
                    _get(attempt, "variant_assignment", None)
                    if attempt is not None
                    else None
                )
                if assignment is not None and _get(assignment, "kind") == "review":
                    revisits.append(event)
        results[item_key] = {
            "state": state,
            "cycle": cycle,
            "revisits": revisits,
        }
    return results


def load_trace_records(trace_dir):
    """读取 Trace 目录（或单个文件）中的 JSONL，仅保留评测所需元数据字段。"""
    if trace_dir is None:
        return []
    path = Path(trace_dir)
    if path.is_file():
        files = [path]
    elif path.is_dir():
        files = sorted(path.glob("*.jsonl"))
    else:
        return []
    records = []
    for file_path in files:
        try:
            lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            # 绝不把凭据、完整模型输入输出带入评测报告。
            records.append({
                key: payload[key]
                for key in TRACE_METADATA_FIELDS
                if key in payload
            })
    return records


def _matches_run(record, run_id):
    if not isinstance(run_id, str) or not run_id:
        return False
    value = _get(record, "run_id")
    if not isinstance(value, str):
        return False
    return value == run_id or value.startswith(run_id + "_")


def summarize_trace_records(records, run_id):
    """汇总某次执行关联的 LLM Trace；A2 的 _kp 后缀按前缀匹配。"""
    matched = []
    for record in records or []:
        module = _get(record, "module", "")
        if not isinstance(module, str) or not module.startswith("LLM:"):
            continue
        if _matches_run(record, run_id):
            matched.append(record)
    if not matched:
        return {
            "status": "未评测",
            "model_requests": 0,
            "network_retries": 0,
            "errors": 0,
            "modules": {},
            "missing_fields": ["trace"],
            "reason": "未找到该执行批次对应的 LLM Trace 记录",
        }
    modules = {}
    network_retries = 0
    errors = 0
    for record in matched:
        module = _get(record, "module", "")
        modules[module] = modules.get(module, 0) + 1
        validation = _get(record, "validation", "")
        if validation == "retry":
            network_retries += 1
        elif validation == "error":
            errors += 1
    return {
        "status": "已评测",
        "model_requests": len(matched),
        "network_retries": network_retries,
        "errors": errors,
        "modules": modules,
        "missing_fields": [],
        "reason": "",
    }


CITATION_COUNTS = (
    "exact_count",
    "normalized_count",
    "fuzzy_count",
    "failed_quote_count",
)


def _retry_report(extraction):
    reason = "缺少 extraction.candidate_decisions"
    decisions = extraction.get("candidate_decisions") if isinstance(extraction, dict) else None
    if not isinstance(decisions, list):
        return {
            "status": "未评测",
            "candidate_count": None,
            "exact": missing_metric("extraction.candidate_decisions", reason),
            "normalized": missing_metric("extraction.candidate_decisions", reason),
            "fuzzy": missing_metric("extraction.candidate_decisions", reason),
            "missed": missing_metric("extraction.candidate_decisions", reason),
            "missing_fields": ["extraction.candidate_decisions"],
            "reason": reason,
        }
    retried = []
    for decision in decisions:
        if not isinstance(decision, dict):
            continue
        round_no = decision.get("round")
        try:
            round_value = int(round_no)
        except (TypeError, ValueError):
            continue
        if round_value > 1:
            retried.append(decision)
    counts = {"exact": 0, "normalized": 0, "fuzzy": 0, "missed": 0}
    for decision in retried:
        match = decision.get("match")
        if match in ("exact", "normalized", "fuzzy"):
            counts[match] += 1
        else:
            counts["missed"] += 1
    total = len(retried)
    return {
        "status": "已评测",
        "candidate_count": total,
        "exact": ratio(counts["exact"], total),
        "normalized": ratio(counts["normalized"], total),
        "fuzzy": ratio(counts["fuzzy"], total),
        "missed": ratio(counts["missed"], total),
        "missing_fields": [],
        "reason": "",
    }


def citation_report(diagnostics):
    """引文四档、可用率与单独的重试分档。"""
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    extraction = diagnostics.get("extraction")
    if not isinstance(extraction, dict):
        missing = [f"extraction.{name}" for name in CITATION_COUNTS]
        reason = "缺少 extraction 引文分档记录"
        return {
            "status": "未评测",
            "candidate_count": None,
            "exact": missing_metric(missing, reason),
            "normalized": missing_metric(missing, reason),
            "fuzzy": missing_metric(missing, reason),
            "missed": missing_metric(missing, reason),
            "available": missing_metric(missing, reason),
            "retry": _retry_report(None),
            "missing_fields": missing,
            "reason": reason,
        }
    missing = []
    for name in CITATION_COUNTS:
        value = extraction.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            missing.append(f"extraction.{name}")
    if missing:
        reason = "缺少 extraction 引文分档计数"
        return {
            "status": "未评测",
            "candidate_count": None,
            "exact": missing_metric(missing, reason),
            "normalized": missing_metric(missing, reason),
            "fuzzy": missing_metric(missing, reason),
            "missed": missing_metric(missing, reason),
            "available": missing_metric(missing, reason),
            "retry": _retry_report(extraction),
            "missing_fields": missing,
            "reason": reason,
        }
    exact_count = extraction["exact_count"]
    normalized_count = extraction["normalized_count"]
    fuzzy_count = extraction["fuzzy_count"]
    failed_count = extraction["failed_quote_count"]
    total = exact_count + normalized_count + fuzzy_count + failed_count
    return {
        "status": "已评测",
        "candidate_count": total,
        "exact": ratio(exact_count, total),
        "normalized": ratio(normalized_count, total),
        "fuzzy": ratio(fuzzy_count, total),
        "missed": ratio(failed_count, total),
        "available": ratio(exact_count + normalized_count, total),
        "retry": _retry_report(extraction),
        "missing_fields": [],
        "reason": "",
    }


def questions_report(diagnostics, target_question_count):
    """首次通过、重出恢复、最终有效与待复核题量。"""
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    decisions = diagnostics.get("a2_decisions")
    missing = []
    if not isinstance(decisions, list):
        missing.append("a2_decisions")
    target_valid = (
        isinstance(target_question_count, (int, float))
        and not isinstance(target_question_count, bool)
        and target_question_count > 0
    )
    if not target_valid:
        missing.append("target_question_count")
    if missing:
        reason = "缺少 " + "、".join(missing)
        return {
            "status": "未评测",
            "target": target_question_count if target_valid else None,
            "first_candidates": None,
            "first_passed": None,
            "first_pass": missing_metric(missing, reason),
            "regenerated_candidates": None,
            "recovered": None,
            "regeneration": missing_metric(missing, reason),
            "final_valid": missing_metric(missing, reason),
            "needs_review": None,
            "missing_fields": missing,
            "reason": reason,
        }
    first = []
    regenerated = []
    for decision in decisions:
        if not isinstance(decision, dict):
            continue
        if decision.get("stage") == "batch_dedup":
            continue
        round_no = decision.get("round")
        try:
            round_value = int(round_no)
        except (TypeError, ValueError):
            continue
        if round_value == 1:
            first.append(decision)
        elif round_value > 1:
            regenerated.append(decision)
    first_candidates = len(first)
    first_passed = sum(1 for item in first if bool(item.get("passed")))
    regenerated_candidates = len(regenerated)
    regenerated_passed = sum(1 for item in regenerated if bool(item.get("passed")))
    entered_regeneration = max(first_candidates - first_passed, 0)
    recovered = min(regenerated_passed, entered_regeneration)
    publication = diagnostics.get("publication")
    if isinstance(publication, list):
        final_valid_count = sum(
            1 for item in publication
            if isinstance(item, dict) and item.get("status") == "active"
        )
        needs_review = sum(
            1 for item in publication
            if isinstance(item, dict) and item.get("status") == "needs_review"
        )
    else:
        final_valid_count = min(target_question_count, first_passed + recovered)
        needs_review = max(target_question_count - final_valid_count, 0)
    return {
        "status": "已评测",
        "target": target_question_count,
        "first_candidates": first_candidates,
        "first_passed": first_passed,
        "first_pass": ratio(first_passed, first_candidates),
        "regenerated_candidates": regenerated_candidates,
        "recovered": recovered,
        "regeneration": ratio(recovered, entered_regeneration),
        "final_valid": ratio(final_valid_count, target_question_count),
        "needs_review": needs_review,
        "missing_fields": [],
        "reason": "",
    }


def _iso(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value if isinstance(value, str) else str(value)


def _execution_entry(
    *,
    run_id,
    status,
    legacy,
    started_at,
    finished_at,
    failure_stage,
    failure_message,
    target_question_count,
    diagnostics,
    trace_records,
):
    citation = citation_report(diagnostics)
    questions = questions_report(diagnostics, target_question_count)
    trace = summarize_trace_records(trace_records, run_id)
    missing_fields = []
    reasons = []
    for part in (citation, questions, trace):
        for field in part.get("missing_fields", []) or []:
            if field not in missing_fields:
                missing_fields.append(field)
        if part.get("reason"):
            reasons.append(part["reason"])
    missing_metrics = [
        name
        for name, part in (("citation", citation), ("questions", questions), ("trace", trace))
        if part.get("status") != "已评测"
    ]
    return {
        "run_id": run_id,
        "status": status,
        "terminal": status in TERMINAL_STATUSES,
        "legacy": bool(legacy),
        "started_at": _iso(started_at),
        "finished_at": _iso(finished_at),
        "failure_stage": failure_stage or "",
        "failure_message": failure_message or "",
        "target_question_count": target_question_count,
        "citation": citation,
        "questions": questions,
        "trace": trace,
        "missing_metrics": missing_metrics,
        "missing_fields": missing_fields,
        "reason": "；".join(reasons),
    }


def _normalize_status(status):
    if isinstance(status, str) and status.strip():
        return status.strip().lower()
    return "unknown"


def _legacy_inferred_status(snapshot):
    if not isinstance(snapshot, dict):
        return "unknown"
    if isinstance(snapshot.get("failure"), dict) and snapshot.get("failure"):
        return "failed"
    if snapshot.get("publication") is not None:
        return "succeeded"
    return "unknown"


def legacy_execution_entries(job, *, trace_records=None):
    """旧任务没有 BuildExecution 时，从 diagnostics 与 history 构造 legacy 条目。"""
    diagnostics = job.diagnostics if isinstance(job.diagnostics, dict) else {}
    history = diagnostics.get("history")
    snapshots = [
        item for item in history if isinstance(item, dict)
    ] if isinstance(history, list) else []
    current = {key: value for key, value in diagnostics.items() if key != "history"}
    entries = []
    raw = []
    for snapshot in snapshots:
        raw.append((snapshot, _legacy_inferred_status(snapshot)))
    if current or not snapshots:
        status = _normalize_status(getattr(job, "status", None))
        if status == "unknown":
            status = _legacy_inferred_status(current)
        raw.append((current, status))
    for snapshot, status in raw:
        run_id = snapshot.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            run_id = None
        failure = snapshot.get("failure") if isinstance(snapshot.get("failure"), dict) else {}
        entries.append(_execution_entry(
            run_id=run_id,
            status=status,
            legacy=True,
            started_at=snapshot.get("started_at"),
            finished_at=snapshot.get("finished_at"),
            failure_stage=failure.get("stage", ""),
            failure_message=failure.get("message", ""),
            target_question_count=snapshot.get("target_question_count"),
            diagnostics=snapshot,
            trace_records=trace_records or [],
        ))
    return entries


def summarize_executions(entries):
    """按 run_id 去重后汇总终态执行数；未终结中断与取消不进入失败分母。"""
    unique = []
    seen = set()
    for entry in entries or []:
        run_id = entry.get("run_id")
        if run_id:
            if run_id in seen:
                continue
            seen.add(run_id)
        unique.append(entry)
    total = len(unique)
    succeeded = sum(1 for item in unique if item.get("status") == "succeeded")
    failed = sum(1 for item in unique if item.get("status") == "failed")
    interrupted = sum(1 for item in unique if item.get("status") == "interrupted")
    cancelled = sum(1 for item in unique if item.get("status") == "cancelled")
    terminal = succeeded + failed
    unknown = max(total - terminal - interrupted - cancelled, 0)
    return {
        "total": total,
        "terminal": terminal,
        "succeeded": succeeded,
        "failed": failed,
        "interrupted": interrupted,
        "cancelled": cancelled,
        "unknown": unknown,
        "failure": ratio(failed, terminal),
    }


def build_evaluation(job, *, run_id=None, trace_records=None):
    """评测单个建库任务（或其中一个执行批次），只读、不写库。"""
    from app.db.models import BuildExecution

    records = list(trace_records or [])
    executions = list(
        BuildExecution.objects.filter(job_id=job.pk).order_by("started_at", "run_id")
    )
    if executions:
        # 有执行批次时忽略 job.diagnostics 里的 history，避免重复计算。
        if run_id is not None:
            executions = [item for item in executions if item.run_id == run_id]
        entries = []
        for execution in executions:
            diagnostics = execution.diagnostics if isinstance(execution.diagnostics, dict) else {}
            failure = (
                diagnostics.get("failure")
                if isinstance(diagnostics.get("failure"), dict)
                else {}
            )
            target = getattr(execution, "target_question_count", None)
            if target is None:
                target = diagnostics.get("target_question_count")
            entries.append(_execution_entry(
                run_id=execution.run_id,
                status=_normalize_status(getattr(execution, "status", None)),
                legacy=False,
                started_at=getattr(execution, "started_at", None),
                finished_at=getattr(execution, "finished_at", None),
                failure_stage=(
                    getattr(execution, "failure_stage", "") or failure.get("stage", "")
                ),
                failure_message=(
                    getattr(execution, "failure_message", "") or failure.get("message", "")
                ),
                target_question_count=target,
                diagnostics=diagnostics,
                trace_records=records,
            ))
    else:
        entries = legacy_execution_entries(job, trace_records=records)
        if run_id is not None:
            entries = [item for item in entries if item.get("run_id") == run_id]
    document_version = getattr(getattr(job, "document", None), "version", None)
    return {
        "scope": {
            "job_id": job.job_id,
            "run_id": run_id,
            "class_id": job.classroom_id,
            "document_id": job.document_id,
            "document_version": document_version,
        },
        "job_id": job.job_id,
        "class_id": job.classroom_id,
        "document_id": job.document_id,
        "document_version": document_version,
        "executions": entries,
        "summary": {"executions": summarize_executions(entries)},
    }


def _job_has_legacy_run(job, run_id):
    diagnostics = job.diagnostics if isinstance(job.diagnostics, dict) else {}
    if diagnostics.get("run_id") == run_id:
        return True
    history = diagnostics.get("history")
    if isinstance(history, list):
        return any(
            isinstance(snapshot, dict) and snapshot.get("run_id") == run_id
            for snapshot in history
        )
    return False


def locate_build_job(job_id=None, run_id=None):
    """定位建库任务：优先 BuildExecution，找不到时回退旧 diagnostics。"""
    from app.db.models import BuildExecution, BuildJob

    if run_id:
        execution = (
            BuildExecution.objects.filter(run_id=run_id)
            .select_related("job", "job__document")
            .first()
        )
        if execution is not None:
            if job_id is not None and execution.job_id != job_id:
                raise LookupError(f"执行批次 {run_id} 不属于建库任务 {job_id}")
            return execution.job
        if job_id is not None:
            job = (
                BuildJob.objects.filter(pk=job_id)
                .select_related("document")
                .first()
            )
            if job is None:
                raise LookupError(f"未找到建库任务：{job_id}")
            if BuildExecution.objects.filter(job_id=job.pk).exists():
                raise LookupError(f"建库任务 {job_id} 未找到执行批次：{run_id}")
            if not _job_has_legacy_run(job, run_id):
                raise LookupError(f"建库任务 {job_id} 未找到执行批次：{run_id}")
            return job
        execution_job_ids = set(
            BuildExecution.objects.values_list("job_id", flat=True)
        )
        for job in BuildJob.objects.select_related("document"):
            if job.pk in execution_job_ids:
                continue
            if _job_has_legacy_run(job, run_id):
                return job
        raise LookupError(f"未找到执行批次：{run_id}")
    if job_id is None:
        raise LookupError("未提供建库任务或执行批次")
    job = BuildJob.objects.filter(pk=job_id).select_related("document").first()
    if job is None:
        raise LookupError(f"未找到建库任务：{job_id}")
    return job
