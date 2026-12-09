"""通用 ID 生成工具（成员乙）。

业务表主键统一用可读的短字符串（如 ``Q07-1``、``s01``），自动生成的记录用
``前缀 + uuid`` 形式，保证跨进程/并发下不冲突，也便于 Trace 与人工排查。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone


def new_id(prefix: str = "") -> str:
    """返回 12 位十六进制短 ID，可带业务前缀。"""
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def new_run_id(prefix: str = "run") -> str:
    """返回形如 ``run_20261209_153000_a1b2c3`` 的运行 ID（Trace 用）。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:6]}"
