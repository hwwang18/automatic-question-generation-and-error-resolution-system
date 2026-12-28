"""SQLite 连接级 PRAGMA（协作文档 §3 第 9 条）。

- ``journal_mode=WAL``：读不阻塞写，Web 与建库 Worker 可并行；
- ``busy_timeout``：遇到短暂锁等待而不是立刻失败；
- ``synchronous=NORMAL``：WAL 下的性能/安全折中；
- ``foreign_keys=ON``：SQLite 默认关闭外键检查，这里显式开启；
- ``temp_store=MEMORY``：将临时排序/索引/事务缓冲放在内存中，避免受慢速系统 ``TEMP`` 目录拖累（导致误导性的 ``unable to open database file``）。
"""

from __future__ import annotations

from django.db.backends.signals import connection_created

_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=5000;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA temp_store=MEMORY;",
)

def _apply_sqlite_pragmas(sender, connection, **kwargs) -> None:  # noqa: ANN001
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        for statement in _PRAGMAS:
            cursor.execute(statement)
            if statement.startswith("PRAGMA journal_mode"):
                mode = cursor.fetchone()[0].lower()
                # SQLite 内存库无法启用 WAL，文件库必须确实启用。
                name = str(connection.settings_dict["NAME"])
                memory_db = name == ":memory:" or (name.startswith("file:") and "mode=memory" in name)
                if mode != "wal" and not (memory_db and mode == "memory"):
                    raise RuntimeError(f"SQLite WAL 启用失败：实际模式为 {mode}")


def register_sqlite_pragmas() -> None:
    """以固定标识幂等注册连接处理器。"""
    connection_created.connect(_apply_sqlite_pragmas, dispatch_uid="app.db.sqlite_pragmas")
