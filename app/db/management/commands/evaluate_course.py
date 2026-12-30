"""只读、固定时间窗口的 FR-38 评测。

学生范围沿用原输出结构；提供 --job-id/--run-id 时增加建库执行批次评测
（引文分档、题目校验重出、终态执行与 Trace），全部只读、不写库。
"""
import json
from collections import Counter
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

from app.db.models import Attempt, ClassMembership, WrongEvent, WrongItem
from app.services.evaluation import (
    STATES,
    analyze_item_events,
    build_evaluation,
    load_trace_records,
    locate_build_job,
    ratio,
    replay,
)


def _parse_time(value):
    if isinstance(value, datetime):
        return value
    return parse_datetime(str(value))


class Command(BaseCommand):
    help = "只读评测指定班级学生或建库执行批次在固定时间窗口内的指标"

    def add_arguments(self, parser):
        parser.add_argument("--class-id")
        parser.add_argument("--accounts", help="学生用户名，逗号分隔")
        parser.add_argument("--start", help="含时区的 ISO 8601 时间")
        parser.add_argument("--cutoff", help="含时区的 ISO 8601 时间，包含此时刻")
        parser.add_argument("--no-history-declared", action="store_true", default=False,
                            help="声明所选账号在开始前无历史作答")
        parser.add_argument("--job-id", dest="job_id", default=None,
                            help="建库任务 ID，评测该任务全部执行批次")
        parser.add_argument("--run-id", dest="run_id", default=None,
                            help="建库执行批次 run_id；可与 --job-id 同时给出")
        parser.add_argument("--trace-dir", dest="trace_dir", default=None,
                            help="Trace JSONL 目录；默认使用 settings.TRACE_DIR")

    def handle(self, *args, **options):
        class_id = options.get("class_id") or None
        accounts = options.get("accounts") or None
        start_raw = options.get("start") or None
        cutoff_raw = options.get("cutoff") or None
        no_history = bool(options.get("no_history_declared"))
        job_id = options.get("job_id") or None
        run_id = options.get("run_id") or None
        trace_dir = options.get("trace_dir") or None

        student_requested = bool(
            any(value is not None for value in (class_id, accounts, start_raw, cutoff_raw))
            or no_history
        )
        build_requested = bool(job_id or run_id)
        if not student_requested and not build_requested:
            raise CommandError(
                "至少提供学生评测范围（--class-id/--accounts/--start/--cutoff）"
                "或建库评测范围（--job-id/--run-id）"
            )

        student_report = None
        if student_requested:
            if not (class_id and accounts and start_raw and cutoff_raw):
                raise CommandError(
                    "学生评测须同时提供 --class-id、--accounts、--start、--cutoff"
                )
            if not no_history:
                raise CommandError("学生评测须声明 --no-history-declared")
            student_report = self._evaluate_students(
                class_id=class_id,
                accounts=accounts,
                start_raw=start_raw,
                cutoff_raw=cutoff_raw,
            )

        build_report = None
        if build_requested:
            try:
                job = locate_build_job(job_id=job_id, run_id=run_id)
            except LookupError as exc:
                raise CommandError(str(exc)) from exc
            trace_path = trace_dir or getattr(settings, "TRACE_DIR", None)
            trace_records = load_trace_records(trace_path)
            build_report = build_evaluation(
                job, run_id=run_id, trace_records=trace_records
            )
            if run_id is not None and not build_report["executions"]:
                raise CommandError(f"未找到执行批次：{run_id}")

        if student_report is not None:
            report = student_report
            if build_report is not None:
                report["build"] = build_report
        else:
            report = {"build": build_report}
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))

    def _evaluate_students(self, *, class_id, accounts, start_raw, cutoff_raw):
        start, cutoff = _parse_time(start_raw), _parse_time(cutoff_raw)
        if not start or not cutoff or not is_aware(start) or not is_aware(cutoff) or start >= cutoff:
            raise CommandError("起止时间须为带时区的 ISO 8601 时间，且开始早于截止")
        names = [x.strip() for x in accounts.split(",") if x.strip()]
        if not names or len(names) != len(set(names)):
            raise CommandError("账号不能为空或重复")
        memberships = list(
            ClassMembership.objects.filter(
                classroom_id=class_id, student__username__in=names
            ).select_related("student")
        )
        if {m.student.username for m in memberships} != set(names):
            raise CommandError("班级不存在，或部分账号不是当前班级成员")
        ids = [m.student_id for m in memberships]
        # 无历史要求针对账号而非只针对本班。
        if Attempt.objects.filter(student_id__in=ids, created_at__lt=start).exists():
            raise CommandError("检测到开始前历史作答，与无历史声明不符")
        if WrongItem.objects.filter(student_id__in=ids, first_wrong_at__lt=start).exists():
            raise CommandError("检测到开始前错题历史，与无历史声明不符")
        attempts = list(
            Attempt.objects.filter(
                student_id__in=ids,
                classroom_id=class_id,
                created_at__gte=start,
                created_at__lte=cutoff,
            ).select_related("variant_assignment", "question")
        )
        items = list(
            WrongItem.objects.filter(
                student_id__in=ids,
                classroom_id=class_id,
                first_wrong_at__gte=start,
                first_wrong_at__lte=cutoff,
            )
        )
        events = list(
            WrongEvent.objects.filter(wrong__in=items, at__lte=cutoff)
            .select_related("attempt__variant_assignment")
            .order_by("id")
        )
        by_item = {item.pk: [] for item in items}
        for event in events:
            by_item[event.wrong_id].append(event)
        analysis = analyze_item_events(by_item)
        states, cycles, unknown = Counter(), {}, []
        revisits = []
        for item in items:
            result = analysis.get(item.pk, {"state": None, "cycle": None, "revisits": []})
            state, cycle = result["state"], result["cycle"]
            if state is None:
                unknown.append(item.pk)
            else:
                states[state] += 1
                cycles[item.pk] = (state, cycle)
            for event in result["revisits"]:
                attempt = getattr(event, "attempt", None)
                if attempt is not None:
                    revisits.append(attempt)
        # 缺失状态时不能将未知项当成任何状态；分母仍为全部唯一错题项。
        n = len(items)
        # 缺失错题项时，不能凭现有行声称状态分布完整。
        item_pairs = {(item.student_id, item.kp_id) for item in items}
        orphan_wrong = [
            a.pk for a in attempts
            if not a.is_correct and (a.student_id, a.question.kp_id) not in item_pairs
        ]
        distribution = (
            {s: ratio(states[s], n) for s in STATES}
            if not unknown and not orphan_wrong else None
        )
        # 以最终处于 RESOLVED 的项为单位，只计最终轮所有已关联分配作答。
        resolved = [item for item in items if cycles.get(item.pk, (None,))[0] == "RESOLVED"]
        linked = {e.attempt_id for e in events if e.attempt_id}
        after_resolution = {e.attempt_id for e in events if e.type == "REVISIT_OK"}
        relevant = [
            a for a in attempts
            if a.variant_assignment_id
            and a.pk not in after_resolution
            and a.variant_assignment.wrong_id in cycles
            and cycles[a.variant_assignment.wrong_id] == ("RESOLVED", a.variant_assignment.cycle_no)
        ]
        missing_links = any(a.pk not in linked for a in relevant)
        complete = (
            not unknown
            and not orphan_wrong
            and not missing_links
            and all(
                any(
                    e.type == "RESOLVED" and e.attempt_id and e.attempt.variant_assignment_id
                    for e in by_item[item.pk]
                    if e.cycle_no == cycles[item.pk][1]
                )
                for item in resolved
            )
        )
        avg = ratio(len(relevant), len(resolved)) if complete else None
        # review 也用于顽固再测；analyze_item_events 已用事件前状态区分回访。
        revisit_complete = not unknown and not orphan_wrong and all(
            a.pk in linked
            for a in attempts
            if a.variant_assignment_id and a.variant_assignment.kind == "review"
        )
        revisit_wrong_rate = (
            ratio(sum(not a.is_correct for a in revisits), len(revisits))
            if revisit_complete else None
        )
        unavailable = []
        if unknown:
            unavailable.append(
                f"有 {len(unknown)} 个错题项的事件链无法按服务端顺序回放，状态分布未评测。"
            )
        if orphan_wrong:
            unavailable.append(
                f"有 {len(orphan_wrong)} 条错答作答未匹配到错题项，状态分布未评测。"
            )
        if missing_links:
            unavailable.append("已消解项的部分变式作答未关联到事件，均用题数未评测。")
        if not complete and not (unknown or orphan_wrong or missing_links):
            unavailable.append("已消解项缺少带变式分配关联的消解事件，均用题数未评测。")
        if not revisit_complete:
            unavailable.append("回访作答与事件关联不完整或状态无法回放，回访答错率未评测。")
        return {
            "scope": {
                "class_id": class_id,
                "accounts": names,
                "start": start.isoformat(),
                "cutoff_inclusive": cutoff.isoformat(),
                "no_history_declared": True,
            },
            "history_check": "未发现开始前作答；不能证明已删除的历史或历史成员关系",
            "attempts": {
                "total": len(attempts),
                "correct": sum(1 for a in attempts if a.is_correct),
                "incorrect": sum(1 for a in attempts if not a.is_correct),
            },
            "wrong_items": n,
            "state_distribution": distribution,
            "unknown_state_item_ids": unknown,
            "unmatched_wrong_attempt_ids": orphan_wrong,
            "average_resolution_questions": avg,
            "revisit_wrong_rate": revisit_wrong_rate,
            "unavailable": unavailable,
        }
