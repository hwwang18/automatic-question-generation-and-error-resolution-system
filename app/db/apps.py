"""app.db 应用配置：注册模型并在连接建立时开启 SQLite WAL。"""

from __future__ import annotations

from django.apps import AppConfig


class DbConfig(AppConfig):
    name = "app.db"
    label = "db"
    verbose_name = "业务数据（成员乙维护）"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # 显式注册 JS MIME，规避部分 Windows 主机注册表映射为 text/plain 导致 nosniff 拒载 htmx.min.js
        import mimetypes

        mimetypes.add_type("application/javascript", ".js", True)

        # 注册 SQLite PRAGMA（WAL + busy_timeout），保证建库 Worker 与 Web 并发写
        from app.db import signals

        signals.register_sqlite_pragmas()
