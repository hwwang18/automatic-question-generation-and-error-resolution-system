# Ubuntu 24.04 部署目录（成员甲负责）

首版部署拓扑：
- **HTTPS 入口**：Caddy（443 端口）
- **Web 应用**：Gunicorn + Django 5.2（监听本机）
- **后台建库**：独立 Python Worker 进程（`python -m app.worker.runner`）
- **数据存储**：SQLite + 私有课件目录 + JSONL Trace 目录

后续在此目录补充：
- `Caddyfile`
- `gunicorn.service`
- `courseware-worker.service`
- `.env.example`
