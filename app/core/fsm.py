"""A4 错题状态机。只处理契约对象，不访问数据库或模型。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib

from app.core.schemas import (
    Attempt, Question, VariantAssignment, WrongEvent, WrongItem, WrongItemSource,
)


class InvalidTransition(ValueError):
    """分配记录不合法、过期或状态不允许迁移。"""


class DefaultWrongFSM:
    def apply_attempt_transition(
        self, *, wrong_item: WrongItem | None, attempt: Attempt,
        question: Question, assignment: VariantAssignment | None,
    ) -> tuple[WrongItem, WrongEvent]:
        if attempt.q_id != question.q_id or question.status != "active":
            raise InvalidTransition("题目与作答不匹配或已停止投放")
        if assignment is not None:
            self._validate_assignment(wrong_item, attempt, question, assignment)
        elif attempt.variant_assignment_id is not None:
            raise InvalidTransition("缺少服务端变式分配记录")

        if wrong_item is None:
            if attempt.is_correct or assignment is not None:
                raise InvalidTransition("首次错题必须由普通题错误开启")
            event = WrongEvent(at=attempt.created_at, type="OPEN", cycle_no=1,
                               attempt_id=attempt.attempt_id)
            identity = f"{attempt.student_id}|{attempt.class_id}|{question.kp_id}"
            item = WrongItem(
                wrong_id="w_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
                student_id=attempt.student_id,
                class_id=attempt.class_id, kp_id=question.kp_id,
                first_wrong_at=attempt.created_at, last_event_at=attempt.created_at,
                sources=[WrongItemSource(attempt_id=attempt.attempt_id, cycle_no=1)],
                events=[event],
            )
            return item, event

        if (wrong_item.student_id, wrong_item.class_id, wrong_item.kp_id) != (
            attempt.student_id, attempt.class_id, question.kp_id
        ):
            raise InvalidTransition("作答不属于该错题项")
        item = wrong_item.model_copy(deep=True)
        if any(event.attempt_id == attempt.attempt_id for event in item.events):
            raise InvalidTransition("该作答已经迁移过状态")
        if attempt.is_correct and assignment is None:
            raise InvalidTransition("普通题答对不改变错题状态")

        if not attempt.is_correct:
            if item.state == "RESOLVED":
                if assignment and assignment.kind != "review":
                    raise InvalidTransition("已消解项只能由回访变式重开")
                item.cycle_no += 1
                item.variant_count = 0
                item.state = "PENDING"
                item.resolved_at = None
                item.resolved_by_attempt_id = None
                kind = "REOPEN"  # T6
            elif assignment is None:
                kind = "SOURCE_ADDED"
            elif item.state == "STUBBORN":
                if assignment.kind != "review":
                    raise InvalidTransition("顽固项只能答再测题")
                kind = "SOURCE_ADDED"
            elif item.state in ("PENDING", "BLOCKED"):
                if assignment.kind not in ("practice", "recovery"):
                    raise InvalidTransition("当前状态不能使用再测题")
                item.variant_count += 1
                if item.variant_count >= item.max_variants:
                    item.state = "STUBBORN"
                    kind = "STUBBORN"  # T4
                else:
                    item.state = "PENDING"
                    kind = "VARIANT_WRONG"  # T3
            else:
                raise InvalidTransition("未知错题状态")
            item.sources.append(WrongItemSource(
                attempt_id=attempt.attempt_id, cycle_no=item.cycle_no,
            ))
        elif item.state == "RESOLVED":
            kind = "REVISIT_OK"
        else:
            if assignment is None:
                raise InvalidTransition("只有变式答对可以消解")
            valid_kind = {"PENDING": "practice", "BLOCKED": "recovery",
                          "STUBBORN": "review"}.get(item.state)
            if assignment.kind != valid_kind:
                raise InvalidTransition("该变式类型不能消解当前状态")
            if item.state != "STUBBORN":
                item.variant_count += 1
            item.state = "RESOLVED"  # T2 / T5 / T8
            item.resolved_at = attempt.created_at
            item.resolved_by_attempt_id = attempt.attempt_id
            kind = "RESOLVED"

        event = WrongEvent(at=attempt.created_at, type=kind, cycle_no=item.cycle_no,
                           attempt_id=attempt.attempt_id)
        item.events.append(event)
        item.last_event_at = attempt.created_at
        return item, event

    def mark_blocked(self, *, wrong_item: WrongItem, reason: str) -> tuple[WrongItem, WrongEvent]:
        if wrong_item.state != "PENDING" or wrong_item.variant_count >= wrong_item.max_variants:
            raise InvalidTransition("只有仍需变式的待消解项可以进入 BLOCKED")
        item = wrong_item.model_copy(deep=True)
        at = datetime.now(timezone.utc)
        event = WrongEvent(at=at, type="BLOCKED", cycle_no=item.cycle_no,
                           detail=reason[:500])
        item.state = "BLOCKED"
        item.last_event_at = at
        item.events.append(event)
        return item, event

    @staticmethod
    def _validate_assignment(item, attempt, question, assignment):
        if item is None or assignment.wrong_id != item.wrong_id:
            raise InvalidTransition("变式不属于该错题项")
        expected = {"PENDING": "practice", "BLOCKED": "recovery",
                    "STUBBORN": "review", "RESOLVED": "review"}
        if assignment.kind != expected[item.state]:
            raise InvalidTransition("分配类型与错题状态不符")
        if item.state in ("PENDING", "BLOCKED") and item.variant_count >= item.max_variants:
            raise InvalidTransition("本轮次数已用完")
        if assignment.consumed or assignment.cycle_no != item.cycle_no:
            raise InvalidTransition("变式已使用或轮次已过期")
        if assignment.q_id != question.q_id or assignment.assignment_id != attempt.variant_assignment_id:
            raise InvalidTransition("提交题目与变式分配不一致")
        if question.type != "single_choice" or not question.evidence.is_student_ready:
            raise InvalidTransition("变式题目或出处不合格")
        if question.kp_id != item.kp_id or question.variant_of is None:
            raise InvalidTransition("变式必须与错题项属于同一知识点")


wrong_fsm = DefaultWrongFSM()
