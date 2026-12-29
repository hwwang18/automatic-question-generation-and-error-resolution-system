# Ubuntu 24.04 部署手册

服务目录为 `/srv/courseware/repo`，虚拟环境为 `/srv/courseware/venv`。Gunicorn 仅监听 `127.0.0.1:8000`，Caddy 是唯一可信代理；不要让其他机器或不可信的本地用户直接访问该端口。Django 在生产环境信任该代理设置的 `X-Forwarded-Proto`，Caddy 会覆盖客户端的该头。私有课件与日志放在 `/srv/courseware/data`，不可由 Caddy 静态暴露。只启动一个 courseware-worker 实例。

1. 安装 Python 3.12、Caddy 后，检出仓库并运行 `bash /srv/courseware/repo/deploy/setup_ubuntu.sh`。确保运行脚本的用户有权限创建虚拟环境和安装依赖，服务用户可读取仓库和虚拟环境。
2. 复制 `deploy/.env.example` 到 `/srv/courseware/.env`，填写随机密钥、实际主机名或 IP、对应的 HTTPS CSRF 来源、临时演示密码和模型配置。例如用 `python3 -c 'import secrets; print(secrets.token_urlsafe(64))'` 生成密钥。设置 `sudo chown root:www-data /srv/courseware/.env && sudo chmod 640 /srv/courseware/.env`。勿提交或公开该文件。`DJANGO_DB_PATH`、`DJANGO_STATIC_ROOT` 保持为绝对路径。
3. 以下每条命令均使用服务相同的工作目录、用户和 systemd EnvironmentFile；不依赖当前 shell 的变量。`seed_demo` 会打印新账号的临时口令，保护终端和日志；默认不会重置已有账号密码。

   ```bash
   cd /srv/courseware/repo
   sudo systemd-run --quiet --wait --pipe --collect -p User=www-data -p Group=www-data -p WorkingDirectory=/srv/courseware/repo -p EnvironmentFile=/srv/courseware/.env /srv/courseware/venv/bin/python manage.py migrate --noinput
   sudo systemd-run --quiet --wait --pipe --collect -p User=www-data -p Group=www-data -p WorkingDirectory=/srv/courseware/repo -p EnvironmentFile=/srv/courseware/.env /srv/courseware/venv/bin/python manage.py seed_demo
   sudo systemd-run --quiet --wait --pipe --collect -p User=www-data -p Group=www-data -p WorkingDirectory=/srv/courseware/repo -p EnvironmentFile=/srv/courseware/.env /srv/courseware/venv/bin/python manage.py collectstatic --noinput
   ```

   使用同样的 `systemd-run` 前缀运行 `manage.py changepassword t01` 等，为每个启用的演示账号分别设置不同的强密码；禁用不需要的账号。预置命令不会覆盖已有密码，切勿使用 `--reset-passwords` 批量重置为同一口令。确保密码不留在命令行参数中。
4. 将 `deploy/Caddyfile` 复制到 `/etc/caddy/Caddyfile`，把 `{$SITE_ADDRESS}` 改为与 `DJANGO_ALLOWED_HOSTS` 和 `DJANGO_CSRF_TRUSTED_ORIGINS` 相符的实际域名或 IP。默认 `tls internal` 需要在访问设备上安全安装并信任 Caddy 内部 CA；如用公网证书，按实际域名和 Caddy 文档配置。验证并启动：

   ```bash
   sudo caddy validate --config /etc/caddy/Caddyfile
   sudo systemctl enable --now gunicorn courseware-worker caddy
   ```

5. 在目标机以步骤 3 的同一 `systemd-run` 前缀运行 `manage.py showmigrations` 和 `manage.py shell -c 'from django.conf import settings; print(settings.DATABASES["default"]["NAME"], settings.STATIC_ROOT)'`，核对数据库、迁移状态和静态目录。检查 Caddy 用户可读取静态文件，但不可读取私有上传目录。

## 待目标机验收

- 从第二台设备验证 HTTPS 证书受信任、教师和学生用各自密码登录、普通及 HTMX POST 成功且 CSRF 仍开启。
- 请求实际 `/static/` 资源并确认成功，确认上传原件不能通过静态路径访问。
- 检查磁盘空间；重启 Gunicorn 后验证账号与历史数据保留。
- 建库中途重启唯一 Worker，验证任务中断及页面重试；真实模型、上传和恢复流程另行冒烟。

## 常见问题排查（Windows 本地 / 生产通用）

- **建库报 `unable to open database file`**：SQLite 在无法及时创建临时文件时也会返回同一报错。项目已在 `app/db/signals.py` 默认开启 `PRAGMA temp_store=MEMORY;`，并将文件库 Worker 互斥锁 `.course-build-*.lock` 放在 `DJANGO_DB_PATH` 同目录（可用 `BUILD_WORKER_LOCK_DIR` 覆盖）；常规上传缓冲上限为 16 MB（`DJANGO_UPLOAD_MAX_MEMORY_BYTES` 可配），减少对系统 `TEMP` 目录的依赖。
- 若本机上传大于 16 MB 的超大课件仍卡顿，请检查并清理系统 `TEMP` 目录（如 `AppData\Local\Temp`），或在终端中将 `TEMP`、`TMP` 指向高速空闲目录。

## 从工作树制作交付候选（R0）

在源仓库根目录运行以下命令。导出程序逐项读取经审核的工作树文件，包含尚未提交的文件。缺件、摘要变化、重复目标或符号链接会中止导出。清单和导出工具留在源仓库，输出目录只含应用、配置、部署模板、依赖声明及测试。不要以 HEAD 归档或整个工作目录替代。

```bash
set -eu
manifest="$PWD/deploy/candidate.sha256"
candidate=$(python3 scripts/export_candidate.py)
(cd "$candidate" && sha256sum -c "$manifest")
echo "$candidate"
```

仅将未运行过的干净副本用于交付。另导出一份做验证，在空虚拟环境安装 requirements.txt，清空继承环境并指定 LLM_MODE=mock，在副本中运行 manage.py check、migrate --noinput、makemigrations --check --dry-run 和 python -m pytest。禁止带入 .env、真实数据或上传测试后的副本。部署时将已验证的同版干净内容放到步骤 1 的 repo 目录。

改版时先对照 git status --short 和清单，逐一审查新增、修改及移除的路径和内容，特别检查配置占位符和测试夹具。对批准的文件用 sha256sum 生成或替换对应行，再复验。清单是受信输入，摘要只核对内容一致性。禁止递归收录工作区、课件、运行库、账号、密钥或 Trace。示例生成工具及其额外依赖不在应用交付范围。

## R1 升级说明

本版增加 db.0004_document_publication。维护窗口内先暂停 Web 和建库 Worker 写入，保留配套旧代码、数据库一致性备份、课件和必要 Trace。按上方部署环境执行 migrate --noinput、migrate --check 和 check，确认后再启动同版进程。回滚使用匹配的备份和代码，旧版不识别停用开关。迁移默认允许原有课件投放，保留每道题原审核状态。既往批量撤题不会被推断成持续停用。

“停用题目”只撤回当时开放的题目。“停用课件”持续阻止该版本投放，撤销未消费分配并中断排队或运行中的建库任务。重新启用后，原本开放的普通题可再次访问，退回题和旧分配不恢复。中断任务按原有重试次数限制手动重试。已打开的旧作答页须刷新。
