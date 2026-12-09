# Ubuntu 24.04 部署手册（成员甲负责）

首版在双系统电脑的 **Ubuntu 24.04 LTS（x86_64）** 上运行，采用三进程拓扑：
- **HTTPS 入口**：`Caddy`（443 端口，反代 `127.0.0.1:8000`）
- **Web 应用**：`Gunicorn + Django 5.2`（`deploy/gunicorn.service`）
- **后台建库**：独立 Worker 进程（`deploy/courseware-worker.service`）

## 目录规划
- `/srv/courseware/repo`：Git 仓库代码
- `/srv/courseware/venv`：Python 3.12 虚拟环境
- `/srv/courseware/data/db.sqlite3`：SQLite 数据库（开启 WAL 模式）
- `/srv/courseware/data/uploads/`：私有课件目录（权限 `750`，**不对外静态暴露**）
- `/srv/courseware/data/traces/`：JSONL 运行轨迹日志

## 部署步骤
1. 拉取仓库到 `/srv/courseware/repo`，检查空间并初始化目录与虚拟环境：
   ```bash
   bash /srv/courseware/repo/deploy/setup_ubuntu.sh
   ```
2. 配置环境变量：
   ```bash
   cp /srv/courseware/repo/deploy/.env.example /srv/courseware/.env
   # 编辑填入 DEEPSEEK_API_KEY、DJANGO_SECRET_KEY 与实际局域网 IP
   ```
3. 执行数据库迁移与演示账号预置（待乙交付 Django 工程后运行）：
   ```bash
   /srv/courseware/venv/bin/python manage.py migrate
   /srv/courseware/venv/bin/python manage.py collectstatic --noinput
   ```
4. 配置 Caddy 并启动三进程：
   ```bash
   sudo cp /srv/courseware/repo/deploy/Caddyfile /etc/caddy/Caddyfile
   sudo systemctl enable --now gunicorn courseware-worker caddy
   ```

## D8 部署验收检查项（对应《项目概述》§12.3）
- [ ] `df -h / .` 确认磁盘空间充足；
- [ ] 同学设备可访问本机 443 端口且证书受信任；
- [ ] `sudo systemctl restart gunicorn` 重启后，账号与历史作答记录完整保留；
- [ ] 建库中途 `sudo systemctl restart courseware-worker` 中断后，任务自动标为 `interrupted`，教师在页面点击「重试」可沿用原课件版本正常跑通且不重复投放题目。
