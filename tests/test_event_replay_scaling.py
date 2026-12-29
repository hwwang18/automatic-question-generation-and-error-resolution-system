"""R5 / P2-04: 事件回放线性化与不凭时间猜测顺序。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services.evaluation import analyze_item_events, replay


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def event(kind, cycle, index=0, *, at=None, pk=None):
    return SimpleNamespace(
        type=kind, cycle_no=cycle,
        at=at if at is not None else START + timedelta(seconds=index),
        pk=pk,
    )


def reference_replay(events):
    """冻结的旧口径参考：仅用于 100 条合法链对照。"""
    state, cycle, previous = None, None, None
    for item in events:
        if previous == item.at and not getattr(item, "pk", None):
            return None, None
        previous = item.at
        kind = item.type
        if kind == "OPEN" and state is None and item.cycle_no == 1:
            state, cycle = "PENDING", 1
        elif kind == "REOPEN" and state == "RESOLVED" and item.cycle_no == cycle + 1:
            state, cycle = "PENDING", item.cycle_no
        elif item.cycle_no != cycle:
            return None, None
        elif kind == "SOURCE_ADDED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
            pass
        elif kind == "VARIANT_WRONG" and state in ("PENDING", "BLOCKED"):
            state = "PENDING"
        elif kind == "STUBBORN" and state in ("PENDING", "BLOCKED"):
            state = "STUBBORN"
        elif kind == "BLOCKED" and state == "PENDING":
            state = "BLOCKED"
        elif kind == "RESOLVED" and state in ("PENDING", "STUBBORN", "BLOCKED"):
            state = "RESOLVED"
        elif kind == "REVISIT_OK" and state == "RESOLVED":
            pass
        else:
            return None, None
    return state, cycle


def legal_sequence(count):
    result = [event("OPEN", 1, 0)]
    cycle = 1
    pattern = ("VARIANT_WRONG", "STUBBORN", "RESOLVED", "REOPEN")
    index = 0
    while len(result) < count:
        kind = pattern[index % len(pattern)]
        if kind == "REOPEN":
            cycle += 1
        result.append(event(kind, cycle, len(result)))
        index += 1
    return result


def test_hundred_events_match_frozen_baseline():
    events = legal_sequence(100)
    assert len(events) == 100
    stats = {}
    assert replay(events, stats=stats) == reference_replay(events) == ("RESOLVED", 25)
    assert stats["events_scanned"] == 100


def test_thousand_events_are_scanned_once_with_constant_state_work():
    events = legal_sequence(1000)
    stats = {}
    result = analyze_item_events({"wrong": events}, stats=stats)
    assert result["wrong"]["state"] == "RESOLVED"
    assert result["wrong"]["cycle"] == 250
    assert stats["events_scanned"] == 1000
    assert stats["state_transitions"] == 1000


def test_ten_thousand_events_scan_volume_is_linear():
    events = legal_sequence(10000)
    stats = {}
    result = analyze_item_events({"wrong": events}, stats=stats)
    assert result["wrong"]["state"] == "RESOLVED"
    assert stats["events_scanned"] == 10000
    assert stats["state_transitions"] == 10000


def test_same_timestamp_uses_primary_key_order_not_time_guess():
    same_time = START
    ordered = [
        event("OPEN", 1, pk=1, at=same_time),
        event("VARIANT_WRONG", 1, pk=2, at=same_time),
        event("RESOLVED", 1, pk=3, at=same_time),
        event("REOPEN", 2, pk=4, at=same_time),
    ]
    assert replay(ordered) == ("PENDING", 2)
    no_pk = [SimpleNamespace(**vars(item)) for item in ordered]
    for item in no_pk:
        item.pk = None
    assert replay(no_pk) == (None, None)
    # Input order is authoritative; descending wall-clock times still follow ID order.
    descending = [
        event("OPEN", 1, pk=1, at=START + timedelta(seconds=30)),
        event("VARIANT_WRONG", 1, pk=2, at=START + timedelta(seconds=20)),
        event("STUBBORN", 1, pk=3, at=START + timedelta(seconds=10)),
        event("RESOLVED", 1, pk=4, at=START),
    ]
    assert replay(descending) == ("RESOLVED", 1)


def test_illegal_or_missing_chain_is_marked_unknown():
    assert replay([event("RESOLVED", 1)]) == (None, None)
    assert replay([event("OPEN", 1), event("REOPEN", 2)]) == (None, None)
    assert replay([event("OPEN", 1), event("RESOLVED", 2)]) == (None, None)
    assert replay([event("OPEN", 1), event("STUBBORN", 2)]) == (None, None)


def test_revisit_uses_event_pre_state_and_excludes_stubborn_retest():
    review = SimpleNamespace(kind="review")
    assignment = SimpleNamespace(variant_assignment=review)
    correct = event("REVISIT_OK", 1, 0)
    correct.attempt = SimpleNamespace(variant_assignment=review)
    wrong_review = event("REOPEN", 2, 1)
    wrong_review.attempt = SimpleNamespace(variant_assignment=review)
    stubborn_correct = event("RESOLVED", 1, 2)
    stubborn_correct.attempt = assignment
    # The stubborn retest is answered while the pre-state is STUBBORN, so it
    # must not be counted as a revisit; the following two events are revisits.
    legal = [
        event("OPEN", 1, 0),
        event("STUBBORN", 1, 1),
        stubborn_correct,
        correct,
        wrong_review,
    ]
    result = analyze_item_events({"wrong": legal}, stats={})
    assert result["wrong"]["state"] == "PENDING"
    assert [item.type for item in result["wrong"]["revisits"]] == ["REVISIT_OK", "REOPEN"]
