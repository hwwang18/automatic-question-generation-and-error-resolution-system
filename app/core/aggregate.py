"""A4 聚合计算。数字与排序均由确定性代码给出。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from app.core.schemas import PolicyConfig


def student_weakness(items, attempts, kp_info: dict, policy: PolicyConfig | None = None,
                     *, now: datetime | None = None) -> list[dict]:
    policy = policy or PolicyConfig()
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    grouped: dict[str, dict] = {}
    for item in items:
        row = grouped.setdefault(item.kp_id, dict(kp_id=item.kp_id, unresolved=0,
            stubborn=0, recent=0, total=0, state=item.state))
        row["unresolved"] += int(item.state in ("PENDING", "BLOCKED"))
        row["stubborn"] += int(item.state == "STUBBORN")
        row["state"] = item.state
        row["wrong_id"] = item.wrong_id
    for attempt in attempts:
        if attempt.is_correct:
            continue
        kp_id = attempt.kp_id
        row = grouped.setdefault(kp_id, dict(kp_id=kp_id, unresolved=0,
            stubborn=0, recent=0, total=0, state=""))
        row["total"] += 1
        row["recent"] += int(attempt.created_at >= cutoff)
    for kp_id, row in grouped.items():
        kp = kp_info.get(kp_id)
        row["title"] = getattr(kp, "title", kp_id)
        row["pages"] = sorted({source.get("page") for source in getattr(kp, "sources", [])
                               if isinstance(source, dict) and source.get("match") in ("exact", "normalized") and source.get("page")})
        row["weakness"] = (policy.stubborn_weight * row["stubborn"]
            + policy.unresolved_weight * row["unresolved"]
            + policy.recent_weight * row["recent"]
            + policy.total_weight * row["total"])
    return sorted(grouped.values(), key=lambda row: (-row["weakness"], row["kp_id"]))


def class_weakness(items, attempts, kp_info: dict, student_count: int,
                   policy: PolicyConfig | None = None, *, now: datetime | None = None) -> list[dict]:
    policy = policy or PolicyConfig()
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    denominator = max(student_count, 1)
    unresolved: dict[str, set] = defaultdict(set)
    stubborn: dict[str, set] = defaultdict(set)
    recent: dict[str, set] = defaultdict(set)
    blocked = Counter(item.kp_id for item in items if item.state == "BLOCKED")
    wrong_options: dict[str, Counter] = defaultdict(Counter)
    for item in items:
        if item.state in ("PENDING", "BLOCKED"):
            unresolved[item.kp_id].add(item.student_id)
        if item.state == "STUBBORN":
            stubborn[item.kp_id].add(item.student_id)
    for attempt in attempts:
        if not attempt.is_correct:
            wrong_options[attempt.kp_id][(attempt.q_id, attempt.answer)] += 1
            if attempt.created_at >= cutoff:
                recent[attempt.kp_id].add(attempt.student_id)
    result = []
    for kp_id, kp in kp_info.items():
        u = len(unresolved[kp_id]) / denominator
        s = len(stubborn[kp_id]) / denominator
        r = len(recent[kp_id]) / denominator
        option_counts = wrong_options[kp_id]
        top = sorted(option_counts, key=lambda key: (-option_counts[key], key))
        result.append(dict(kp_id=kp_id, title=kp.title,
            blocked=blocked[kp_id], unresolved_count=len(unresolved[kp_id]),
            stubborn_count=len(stubborn[kp_id]), students=student_count,
            unresolved_rate=round(u, 4) if student_count else None,
            stubborn_rate=round(s, 4) if student_count else None,
            recent_wrong_rate=round(r, 4) if student_count else None,
            weakness=round(policy.stubborn_weight * s + policy.unresolved_weight * u
                           + policy.recent_weight * r, 4),
            top_wrong_question=top[0][0] if top else None,
            top_wrong_option=top[0][1] if top else None,
            top_wrong_count=option_counts[top[0]] if top else 0,
            pages=sorted({source.get("page") for source in (kp.sources or [])
                          if isinstance(source, dict) and source.get("match") in ("exact", "normalized") and source.get("page")})))
    return sorted(result, key=lambda row: (-row["weakness"], row["kp_id"]))
