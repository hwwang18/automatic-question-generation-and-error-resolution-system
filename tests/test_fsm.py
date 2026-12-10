"""T1–T8 守卫、轮次与变式上限。"""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.fsm import DefaultWrongFSM, InvalidTransition
from app.core.schemas import Attempt, VariantAssignment


def _attempt(n, question, *, correct=False, assignment=None):
    return Attempt(attempt_id=f"a{n}", student_id="s01", class_id="cls_01",
        q_id=question.q_id, answer=question.answer if correct else "C",
        is_correct=correct, latency_s=1,
        created_at=datetime(2026, 12, 10, tzinfo=timezone.utc) + timedelta(minutes=n),
        variant_assignment_id=assignment.assignment_id if assignment else None)


def _variant(question, q_id):
    return question.model_copy(update={"q_id": q_id,
        "variant_of": question.q_id, "variant_axis": "representation"})


def _assignment(item, question, n, kind="practice"):
    return VariantAssignment(assignment_id=f"v{n}", wrong_id=item.wrong_id,
        cycle_no=item.cycle_no, q_id=question.q_id, kind=kind)


def test_t1_to_t4_and_t5(question):
    fsm = DefaultWrongFSM()
    item, event = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    assert (item.state, event.type, len(item.sources)) == ("PENDING", "OPEN", 1)
    variant = _variant(question, "vquestion")
    for n in (2, 3, 4):
        assignment = _assignment(item, variant, n)
        item, event = fsm.apply_attempt_transition(wrong_item=item,
            attempt=_attempt(n, variant, assignment=assignment),
            question=variant, assignment=assignment)
    assert (item.state, item.variant_count, event.type) == ("STUBBORN", 3, "STUBBORN")
    retest = _assignment(item, variant, 5, "review")
    item, event = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(5, variant, correct=True, assignment=retest),
        question=variant, assignment=retest)
    assert (item.state, event.type, item.resolved_by_attempt_id) == ("RESOLVED", "RESOLVED", "a5")


def test_t2_t6_and_reopen_source(question):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    variant = _variant(question, "vquestion")
    assigned = _assignment(item, variant, 2)
    item, _ = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(2, variant, correct=True, assignment=assigned),
        question=variant, assignment=assigned)
    assert item.state == "RESOLVED" and item.variant_count == 1
    item, event = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(3, question), question=question, assignment=None)
    assert (item.state, item.cycle_no, item.variant_count, event.type) == ("PENDING", 2, 0, "REOPEN")
    assert len(item.sources) == 2 and item.resolved_at is None


def test_t7_t8_and_recovery_wrong(question):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    item, event = fsm.mark_blocked(wrong_item=item, reason="模型出题失败")
    assert (item.state, event.type) == ("BLOCKED", "BLOCKED")
    variant = _variant(question, "vquestion")
    recovery = _assignment(item, variant, 2, "recovery")
    item, event = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(2, variant, assignment=recovery),
        question=variant, assignment=recovery)
    assert (item.state, item.variant_count, event.type) == ("PENDING", 1, "VARIANT_WRONG")
    item, _ = fsm.mark_blocked(wrong_item=item, reason="again")
    recovery = _assignment(item, variant, 3, "recovery")
    item, event = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(3, variant, correct=True, assignment=recovery),
        question=variant, assignment=recovery)
    assert (item.state, event.type) == ("RESOLVED", "RESOLVED")


def test_invalid_assignment_does_not_change_item(question):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    variant = _variant(question, "vquestion")
    assignment = _assignment(item, variant, 2).model_copy(update={"cycle_no": 999})
    with pytest.raises(InvalidTransition):
        fsm.apply_attempt_transition(wrong_item=item,
            attempt=_attempt(2, variant, correct=True, assignment=assignment),
            question=variant, assignment=assignment)
    assert item.state == "PENDING" and item.variant_count == 0


def test_ordinary_correct_never_resolves_and_stubborn_retest_wrong_stays_stubborn(question):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    with pytest.raises(InvalidTransition):
        fsm.apply_attempt_transition(wrong_item=item,
            attempt=_attempt(2, question, correct=True), question=question,
            assignment=None)
    variant = _variant(question, "vquestion")
    for n in (3, 4, 5):
        assigned = _assignment(item, variant, n)
        item, _ = fsm.apply_attempt_transition(wrong_item=item,
            attempt=_attempt(n, variant, assignment=assigned),
            question=variant, assignment=assigned)
    assert item.state == "STUBBORN"
    retest = _assignment(item, variant, 6, "review")
    item, event = fsm.apply_attempt_transition(wrong_item=item,
        attempt=_attempt(6, variant, assignment=retest),
        question=variant, assignment=retest)
    assert item.state == "STUBBORN" and event.type == "SOURCE_ADDED"
    assert item.variant_count == 3 and len(item.sources) == 5


@pytest.mark.parametrize("change", [
    {"wrong_id": "another-wrong"}, {"consumed": True}, {"cycle_no": 999},
    {"q_id": "another-question"},
])
def test_foreign_consumed_expired_or_mismatched_variant_is_rejected(question, change):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    variant = _variant(question, "vquestion")
    assigned = _assignment(item, variant, 2).model_copy(update=change)
    with pytest.raises(InvalidTransition):
        fsm.apply_attempt_transition(wrong_item=item,
            attempt=_attempt(2, variant, correct=True, assignment=assigned),
            question=variant, assignment=assigned)
    assert item.state == "PENDING" and item.variant_count == 0


def test_cross_kp_or_fuzzy_variant_cannot_resolve(question):
    fsm = DefaultWrongFSM()
    item, _ = fsm.apply_attempt_transition(wrong_item=None,
        attempt=_attempt(1, question), question=question, assignment=None)
    variant = _variant(question, "vquestion")
    for invalid in (variant.model_copy(update={"kp_id": "other"}),
                    variant.model_copy(update={"evidence": question.evidence.model_copy(
                        update={"match": "fuzzy"})})):
        assigned = _assignment(item, invalid, 2)
        with pytest.raises(InvalidTransition):
            fsm.apply_attempt_transition(wrong_item=item,
                attempt=_attempt(2, invalid, correct=True, assignment=assigned),
                question=invalid, assignment=assigned)
    assert not item.resolved_at
