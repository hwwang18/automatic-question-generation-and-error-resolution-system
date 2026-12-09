"""SQLite 连接级 PRAGMA（协作文档 §3 第 9 条）。

- ``journal_mode=WAL``：读不阻塞写，Web 与建库 Worker 可并行；
- ``busy_timeout``：遇到短暂锁等待而不是立刻失败；
- ``synchronous=NORMAL``：WAL 下的性能/安全折中；
- ``foreign_keys=ON``：SQLite 默认关闭外键检查，这里显式开启。
"""

from __future__ import annotations

from django.db.backends.signals import connection_created
from django.dispatch import receiver

_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=5000;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)

_registered = False


@receiver(connection_created)
def _apply_sqlite_pragmas(sender, connection, **kwargs) -> None:  # noqa: ANN001
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        for statement in _PRAGMAS:
            try:
                cursor.execute(statement)
            except Exception:  # pragma: no cover - 内存库不支持 WAL
                # 测试用 ``:memory:`` 数据库对 PRAGMA journal_mode=WAL 会返回 memory，
                # 这里静默忽略，不影响功能。
                pass


def register_sqlite_pragmas() -> None:
    """幂等注册（``ready()`` 在测试中可能被多次调用）。"""
    global _registered
    if _registered:
        return
    connection_created.connect(
        _apply_sqlite_pragmas,
        dispatch_uid="app.db.sqlite_pragmas",
    )
    _registered = True
