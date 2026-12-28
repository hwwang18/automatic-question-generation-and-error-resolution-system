from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from django.core.management import call_command
from django.core.management.base import CommandError
import pytest

from app.db.management.commands.evaluate_course import ratio, replay


def events(*kinds):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cycle = 1
    result = []
    for i, kind in enumerate(kinds):
        if kind == "REOPEN":
            cycle += 1
        result.append(SimpleNamespace(type=kind, cycle_no=cycle, at=start + timedelta(seconds=i)))
    return result


def test_reopen_is_pending_and_single_item():
    assert replay(events("OPEN", "RESOLVED", "REOPEN")) == ("PENDING", 2)
    assert replay(events("OPEN", "BLOCKED", "VARIANT_WRONG", "STUBBORN")) == ("STUBBORN", 1)


def test_ambiguous_or_incomplete_history_not_invented():
    seq = events("OPEN", "RESOLVED")
    seq[1].at = seq[0].at
    assert replay(seq) == (None, None)
    assert replay(events("RESOLVED")) == (None, None)
    assert ratio(0, 0) == {"numerator": 0, "denominator": 0, "value": None, "status": "未评测"}


def test_requires_fixed_aware_window():
    with pytest.raises(CommandError):
        call_command("evaluate_course", class_id="c", accounts="s", start="2026-01-01T00:00:00", cutoff="2026-01-02T00:00:00", no_history_declared=True)
