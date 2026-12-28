"""只读、固定时间窗口的 FR-38 评测。"""
import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

from app.db.models import Attempt, ClassMembership, WrongEvent, WrongItem

STATES = ("PENDING", "RESOLVED", "STUBBORN", "BLOCKED")


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None,
            "status": "已评测" if denominator else "未评测"}


def replay(events):
    """按服务端自增事件 ID 回放，缺少序号时拒绝推断同时间事件顺序。"""
    state, cycle, previous = None, None, None
    for event in events:
        if previous == event.at and not getattr(event, "pk", None):
            return None, None
        previous = event.at
        t = event.type
        if t == "OPEN" and state is None and event.cycle_no == 1:
            state, cycle = "PENDING", 1
        elif t == "REOPEN" and state == "RESOLVED" and event.cycle_no == cycle + 1:
            state, cycle = "PENDING", event.cycle_no
        elif event.cycle_no != cycle:
            return None, None
        elif t == "SOURCE_ADDED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
            pass
        elif t == "VARIANT_WRONG" and state in ("PENDING", "BLOCKED"):
            state = "PENDING"
        elif t == "STUBBORN" and state in ("PENDING", "BLOCKED"):
            state = "STUBBORN"
        elif t == "BLOCKED" and state == "PENDING":
            state = "BLOCKED"
        elif t == "RESOLVED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
            state = "RESOLVED"
        elif t == "REVISIT_OK" and state == "RESOLVED":
            pass
        else:
            return None, None
    return state, cycle


class Command(BaseCommand):
    help = "只读评测指定班级与学生账号在固定时间窗口内的错题流程"

    def add_arguments(self, parser):
        parser.add_argument("--class-id", required=True)
        parser.add_argument("--accounts", required=True, help="学生用户名，逗号分隔")
        parser.add_argument("--start", required=True, help="含时区的 ISO 8601 时间")
        parser.add_argument("--cutoff", required=True, help="含时区的 ISO 8601 时间，包含此时刻")
        parser.add_argument("--no-history-declared", action="store_true", required=True,
                            help="声明所选账号在开始前无历史作答")

    def handle(self, *args, **options):
        start, cutoff = parse_datetime(options["start"]), parse_datetime(options["cutoff"])
        if not start or not cutoff or not is_aware(start) or not is_aware(cutoff) or start >= cutoff:
            raise CommandError("起止时间须为带时区的 ISO 8601 时间，且开始早于截止")
        names = [x.strip() for x in options["accounts"].split(",") if x.strip()]
        if not names or len(names) != len(set(names)):
            raise CommandError("账号不能为空或重复")
        memberships = list(ClassMembership.objects.filter(classroom_id=options["class_id"],
                           student__username__in=names).select_related("student"))
        if {m.student.username for m in memberships} != set(names):
            raise CommandError("班级不存在，或部分账号不是当前班级成员")
        ids = [m.student_id for m in memberships]
        # 无历史要求针对账号而非只针对本班。
        if Attempt.objects.filter(student_id__in=ids, created_at__lt=start).exists():
            raise CommandError("检测到开始前历史作答，与无历史声明不符")
        if WrongItem.objects.filter(student_id__in=ids, first_wrong_at__lt=start).exists():
            raise CommandError("检测到开始前错题历史，与无历史声明不符")
        attempts = list(Attempt.objects.filter(student_id__in=ids, classroom_id=options["class_id"],
                        created_at__gte=start, created_at__lte=cutoff).select_related("variant_assignment", "question"))
        items = list(WrongItem.objects.filter(student_id__in=ids, classroom_id=options["class_id"],
                     first_wrong_at__gte=start, first_wrong_at__lte=cutoff))
        events = list(WrongEvent.objects.filter(wrong__in=items, at__lte=cutoff)
                      .select_related("attempt__variant_assignment").order_by("id"))
        by_item = {item.pk: [] for item in items}
        for event in events:
            by_item[event.wrong_id].append(event)
        states, cycles, unknown = Counter(), {}, []
        for item in items:
            state, cycle = replay(by_item[item.pk])
            if state is None:
                unknown.append(item.pk)
            else:
                states[state] += 1
                cycles[item.pk] = (state, cycle)
        # 缺失状态时不能将未知项当成任何状态；分母仍为全部唯一错题项。
        n = len(items)
        # 缺失错题项时，不能凭现有行声称状态分布完整。
        item_pairs = {(item.student_id, item.kp_id) for item in items}
        orphan_wrong = [a.pk for a in attempts if not a.is_correct and
                        (a.student_id, a.question.kp_id) not in item_pairs]
        distribution = {s: ratio(states[s], n) for s in STATES} if not unknown and not orphan_wrong else None
        # 以最终处于 RESOLVED 的项为单位，只计最终轮所有已关联分配作答。
        resolved = [item for item in items if cycles.get(item.pk, (None,))[0] == "RESOLVED"]
        linked = {e.attempt_id for e in events if e.attempt_id}
        after_resolution = {e.attempt_id for e in events if e.type == "REVISIT_OK"}
        relevant = [a for a in attempts if a.variant_assignment_id and a.pk not in after_resolution and
                    a.variant_assignment.wrong_id in cycles and
                    cycles[a.variant_assignment.wrong_id] == ("RESOLVED", a.variant_assignment.cycle_no)]
        missing_links = any(a.pk not in linked for a in relevant)
        complete = not unknown and not orphan_wrong and not missing_links and all(
            any(e.type == "RESOLVED" and e.attempt_id and e.attempt.variant_assignment_id
                for e in by_item[item.pk] if e.cycle_no == cycles[item.pk][1]) for item in resolved)
        avg = ratio(len(relevant), len(resolved)) if complete else None
        # review 也用于顽固再测，仅从事件回放判断消解后回访。
        revisits = []
        for item in items:
            previous = []
            for e in by_item[item.pk]:
                before, _ = replay(previous)
                if before == "RESOLVED" and e.attempt_id and e.attempt.variant_assignment_id and e.attempt.variant_assignment.kind == "review":
                    revisits.append(e.attempt)
                previous.append(e)
        revisit_complete = not unknown and not orphan_wrong and all(a.pk in linked for a in attempts if a.variant_assignment_id and a.variant_assignment.kind == "review")
        report = {
            "scope": {"class_id": options["class_id"], "accounts": names, "start": start.isoformat(), "cutoff_inclusive": cutoff.isoformat(), "no_history_declared": True},
            "history_check": "未发现开始前作答；不能证明已删除的历史或历史成员关系",
            "attempts": {"total": len(attempts), "correct": sum(a.is_correct for a in attempts), "incorrect": sum(not a.is_correct for a in attempts)},
            "wrong_items": n, "state_distribution": distribution, "unknown_state_item_ids": unknown, "unmatched_wrong_attempt_ids": orphan_wrong,
            "average_resolution_questions": avg,
            "revisit_wrong_rate": ratio(sum(not a.is_correct for a in revisits), len(revisits)) if revisit_complete else None,
            "unavailable": ["引文定位分档、题目校验重出和流程失败缺少完整可回溯元数据；未评测。", "均用题数或回访率为 null 时，事件/作答关联不完整或状态无法回放；未评测。"],
        }
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
