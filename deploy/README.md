# Ubuntu 24.04 部署手册

服务目录为 `/srv/courseware/repo`，虚拟环境为 `/srv/courseware/venv`。Gunicorn 仅监听 `127.0.0.1:8000`，Caddy 是唯一可信代理；不要让其他机器或不可信的本地用户直接访问该端口。Django 在生产环境信任该代理设置的 `X-Forwarded-Proto`，Caddy 会覆盖客户端的该头。私有课件与日志放在 `/srv/courseware/data`，不可由 Caddy 静态暴露。只启动一个 courseware-worker 实例。

1. 安装 Python 3.12、Caddy 后，检出仓库并运行 `bash /srv/courseware/repo/deploy/setup_ubuntu.sh`。确保运行脚本的用户有权限创建虚拟环境和安装依赖，服务用户可读取仓库和虚拟环境。
2. 复制 `deploy/.env.example` 到 `/srv/courseware/.env`，填写随机密钥、实际主机名或 IP、对应的 HTTPS CSRF 来源、模型配置。删除 DEMO_PASSWORD，明确 DJANGO_DEBUG=false，DJANGO_SECRET_KEY 至少 50 个随机字符。LLM_MODE=api 时必须替换密钥占位值。例如用 `python3 -c 'import secrets; print(secrets.token_urlsafe(64))'` 生成密钥。设置 `sudo chown root:www-data /srv/courseware/.env && sudo chmod 640 /srv/courseware/.env`。勿提交或公开该文件。`DJANGO_DB_PATH`、`DJANGO_STATIC_ROOT` 保持为绝对路径。
   安装脚本以 www-data 验证虚拟环境能导入 Django、执行 Gunicorn。已有环境若权限不符，先修复目录遍历与读取权限，勿授予服务用户写入虚拟环境的权限。

3. 以下每条命令均使用服务相同的工作目录、用户和 systemd EnvironmentFile；不依赖当前 shell 的变量。生产禁止 seed_demo。先检查配置，空库迁移后交互创建管理员，禁止跳过密码校验。已有管理员时省略创建。任何检查失败均停止发布。

   ```bash
   cd /srv/courseware/repo
   manage() {
     sudo systemd-run --quiet --wait --pty --collect -p User=www-data -p Group=www-data -p UMask=0027 -p WorkingDirectory=/srv/courseware/repo -p EnvironmentFile=/srv/courseware/.env /srv/courseware/venv/bin/python manage.py "$@"
   }
   manage shell -c 'import os, sys; os.getenv("DJANGO_DEBUG") == "false" or sys.exit("必须配置 DJANGO_DEBUG=false")'
   manage shell -c 'import sys; from django.conf import settings as s; s.LLM_MODE in ("api", "mock") or sys.exit("请指定模型模式")'
   manage shell -c 'import sys; from django.conf import settings as s; s.LLM_MODE == "api" and s.DEEPSEEK_API_KEY.strip() in ("","sk-replace-me") and sys.exit("请配置模型密钥")'
   manage check
   manage migrate --noinput
   manage migrate --check
   manage createsuperuser
   manage check_admin_access
   manage collectstatic --noinput
   ```

   db.0010 增加首次改密标记，存量默认关闭。从 0009 升级时先执行 manage check_admin_access 并备份，迁移后用新版复查。确认 data、uploads、traces、logs 为 0750，三服务 UMask=0027。
   管理员预检只能排除禁用、权限不足或设置为不可用密码的账号，不能从散列验证旧密码强度。升级前确认有可用管理员，升级后在维护窗口以生产配置通过 HTTPS 登录 /admin/ 并核实教师创建权限，再开放业务。若因旧口令被拒，授权运维在同一服务环境交互执行 `manage changepassword <管理员用户名>`（替换占位符），通过私密渠道交付新强密码，再次预检及实登。不要把密码放进命令行或日志。

4. 将 `deploy/Caddyfile` 复制到 `/etc/caddy/Caddyfile`，把 `{$SITE_ADDRESS}` 改为与 `DJANGO_ALLOWED_HOSTS` 和 `DJANGO_CSRF_TRUSTED_ORIGINS` 相符的实际域名或 IP。默认 `tls internal` 需要在访问设备上安全安装并信任 Caddy 内部 CA；如用公网证书，按实际域名和 Caddy 文档配置。验证并启动：

   ```bash
   sudo caddy validate --config /etc/caddy/Caddyfile
   sudo systemctl enable --now gunicorn courseware-worker courseware-online caddy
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

## R3 升级和预算

停写并备份数据库、原件、必要 Trace 和对应应用版本，先在隔离副本上执行迁移。db.0006 按班级回填普通题和变式题干指纹。如果同班存在多道同指纹的开放普通题，迁移会列出班级及题号并回滚。请在旧版中核对答案和引文，人工撤回冗余题后重试，不要删题、跳过迁移或直接改迁移记录。停用整份课件会保留题目状态，释放指纹需撤回题目。

默认不执行 OCR。启用前配置 COURSEWARE_OCR_BIN 和中文、英文语言包。各预算变量见 .env.example。单进程同时运行一个 OCR，单页子进程 30 秒，整件 120 秒，最多 30 页，连续失败 3 页即停止，渲染上限 1600 万像素。同步渲染无法中途打断。文字层不受 OCR 停止影响。检查建库 diagnostics.parse 的缺页和警告，抽检公式及符号。

模型请求默认按 32768 上下文、4096 输出预留做保守计量，发送前检查序列化请求的 UTF-8 字节数。预算不足时抽取会重新切片，变式会减少历史；固定部分超限时需检查输入或客户端预算。真实模型限额和性能须在 R8 现场复验。

## R4 在线任务与服务器核验

db.0007 新增在线任务表和作答索引。维护前暂停 Web、建库和在线 Worker，备份同版应用、SQLite、课件与必要 Trace。先在隔离副本执行 `python manage.py migrate --noinput`、`python manage.py migrate --check` 和 `python manage.py check`。旧库经过 db.0006 时仍须先处理重复题。回滚使用同版备份。

Web 提交只负责判分。讲解和复习任务的 POST 返回 202 及 Location，浏览器每 2 秒查询本人进度。在线 Worker 由 `python manage.py online_worker` 启动，单次排查使用 `--once`。部署时将 courseware-online.service 与已有服务一起安装并重新加载 systemd。原 courseware-worker 仅消费建库任务，不能代替在线 Worker。两者须指向同一数据库。排障先查在线服务状态、日志、任务状态与租约，避免输出密钥、题干及作答内容。

### D5 服务器复验（待确认）

.env.example 中并发 2、每人最多 3 项待处理、租约 60 秒、截止 300 秒、最多执行 2 次均为本地试测起点。未核准生产容量或真实模型预算。先在独立副本和无正式凭据的环境中运行。不要把任何线上数据库路径传给 pytest。

```sh
set -eu
lab=$(mktemp -d)
export LLM_MODE=mock DJANGO_DB_PATH="$lab/base.sqlite3" DJANGO_TEST_DB_PATH="$lab/test.sqlite3"
export TRACE_DIR="$lab/traces" COURSEWARE_ROOT="$lab/uploads"
export RUN_R4_LOAD=1
python -m pytest -o addopts= -p no:cacheprovider -s -q --tb=short tests/test_r4_load.py
```

该命令使用 Django 测试客户端、6 个 Web 线程、2 个在线消费者、30 名学生、15 秒模拟讲解延迟。记录 R4_LOAD 行的两项 P95、失败数、操作系统和 Python 版本。包含线程池排队时间。首页和判分各 10 个探针，最近秩 P95 即各自最大值。用例会在超过 1 秒或 500 毫秒时失败，请保留原始数据。另在隔离的实际服务栈核对 Gunicorn 进程数、数据库磁盘、HTTPS 与独立 Worker 的表现，记录 CPU、内存、队列等待及至少三轮结果。实机指标和真实 API 预算仍待确认。

## R5 评测证据与执行批次

db.0008 新增 BuildExecution 执行批次表和 Question.build_execution 关联，迁移只建表与字段，不回填旧批次，不改写历史题目、作答或事件。维护窗口内先暂停 Web、建库和在线 Worker，保留同版应用、数据库一致性备份、课件及必要 Trace，在隔离副本执行 `python manage.py migrate --noinput`、`python manage.py migrate --check` 和 `python manage.py check`，确认后再启动同版进程。旧任务没有执行批次记录时，评测会列为 legacy 并标记缺失字段，不虚构指标。

每次建库认领在同一个事务创建执行批次，记录 run_id、模型调用与校验诊断、候选判定、失败阶段及发布结果；停用课件会将在途执行标为 cancelled，Worker 意外中断标为 interrupted。失败/成功重试均保留独立批次。评测命令只读，建议核验时使用授权副本或只读备份，不要把正式数据库路径交给 pytest。示例：

```sh
python manage.py evaluate_course --class-id cls_01 --accounts s01 \
  --start 2026-01-01T00:00:00+08:00 --cutoff 2026-01-31T23:59:59+08:00 \
  --no-history-declared
python manage.py evaluate_course --job-id <job_id> --trace-dir /srv/courseware/data/trace
python manage.py evaluate_course --run-id <run_id> --trace-dir /srv/courseware/data/trace
```

建库输出中的 `build.executions` 按执行批次列出引文四档与可用率、首次通过/重出恢复/最终有效、Trace 请求与网络重试数及缺失字段；`summary.executions` 只按 succeeded/failed 计终态分母，cancelled 单列并排除，interrupted 与未知状态不入分母。Trace 汇总只保留运行标识、模块与校验状态等元数据，不输出凭据或完整模型输入输出。事件回放按服务端自增 ID 单遍扫描，同一时间戳缺少主键时标为未知，不凭时间猜测顺序。

## R6 账号权限、邀请与本地 HTMX

db.0009 只新增 ClassInvitation 与 ManagementAudit 两张表，不改写既有账号、角色、权限、班级或成员关系。维护窗口内暂停 Web、建库和在线 Worker，备份同版应用与数据库。升级前先运行 `python manage.py check_admin_access`，确认至少有一名启用中的 staff 管理员具备 `db.add_user`（超级用户也满足）；若命令报错，先用 `python manage.py createsuperuser` 在维护窗口内建立管理员并重新检查，禁止无管理员时升级。执行 `migrate --noinput`、`migrate --check`、`check` 后再运行一次预检。该检查只输出账号名和数量，不输出密码、邮箱或学习记录。

权限矩阵按 D2 实施：只有启用中的 staff 且具 `db.add_user` 的授权管理员可在教师注册页创建教师；新教师不继承 staff、超级用户、用户权限或组。普通教师只能管理本人负责的班级、在本班创建新学生、邀请或移出本班学生。已有账号不能由教师直接加入班级：教师发送邀请后，学生必须登录并在“我的班级”页面确认，才产生成员关系；拒绝、撤回和移出均保留记录与学习历史。学生只能访问本人记录；管理员后台只开放账号与只读邀请/审计页面，不默认开放个人作答和错题明细。教师未新增直接修改错题的路由。管理员入口仍是 `/admin/`，授权管理员可在其中查看账号授权和管理审计；审计记录只读。

浏览器端 HTMX 已固定为 2.0.4 本地资源（`app/ui/static/vendor/htmx/htmx.min.js`），从 npm 的 htmx.org 2.0.4 发布包提取并核对 SHA-256、SRI 与 0BSD 许可证，来源和校验值见 `PROVENANCE.json`。部署时执行 `python manage.py collectstatic --noinput`，由现有 Caddy 的 `/static/*` 提供，页面不再请求 unpkg。表单均保留普通 POST 的 method/action，禁用浏览器脚本后仍可提交；这只是解除浏览器对公网 CDN 的依赖，不表示模型调用可离线。升级后应检查本地脚本可访问、教师建库轮询、学生答题局部刷新，以及禁用脚本时普通表单提交；再核验上传原件不可经静态路径访问。

## R8 本地验收、备份恢复与实机核验

2026-12-30 已在隔离 Ubuntu 24.04 环境完成 R8 本地验收，见[测试报告 §19](../docs/测试报告.md#19-r8-验证记录)。本地结果包括真实 Firefox 禁用脚本/阻断公网 CDN 的浏览器走查、生产配置下 Gunicorn 3×2 线程与自签 TLS 启动、静态收集、管理员预检、四阶段 Worker 中断恢复、备份恢复，以及经用户单独授权的真实模型双格式建库与在线讲解/变式。以上不替代目标机的 Caddy、systemd、正式 HTTPS、服务器 P1-04/D5 复验和人工语义抽检。

### 真实浏览器验收脚本

脚本会创建独立的临时 SQLite、上传与 Trace 目录，使用 Mock 模式和本机 Firefox/geckodriver，不读取正式 `.env` 或数据库。它通过失效的 HTTP/HTTPS 代理阻断公网并放行 localhost，覆盖匿名跳转、禁用 JavaScript 的登录与普通 POST 作答、HTMX 轮询到终态停止、跨班 404 和同班学生历史隔离。

```sh
set -eu
export FIREFOX_BINARY=/snap/firefox/current/usr/lib/firefox/firefox
export GECKODRIVER_BINARY=/snap/firefox/current/usr/lib/firefox/geckodriver
/srv/courseware/venv/bin/python /srv/courseware/repo/scripts/r8_browser_acceptance.py \
  --artifacts-dir /tmp/r8-browser
```

若目标机的 Firefox/geckodriver 路径不同，修改上述两个环境变量。脚本只写临时目录和指定的产物目录；失败时保留 `server.log`、`geckodriver.log` 与 JSON 结果。真实浏览器仍需在目标机从第二台设备验证 HTTPS 证书、登录与上传流程。

### 备份与恢复

`deploy/setup_ubuntu.sh` 会创建 `/srv/courseware/backups`。维护窗口内先停止三类写入进程，保留同版应用版本，再执行一致性备份。以下命令使用与 systemd 服务相同的用户、工作目录和环境文件，不要在命令中打印 `.env`：

```sh
sudo systemctl stop gunicorn courseware-worker courseware-online
stamp=$(date +%Y%m%d-%H%M%S)
sudo systemd-run --quiet --wait --pipe --collect \
  -p User=www-data -p Group=www-data -p WorkingDirectory=/srv/courseware/repo \
  -p EnvironmentFile=/srv/courseware/.env \
  /srv/courseware/venv/bin/python /srv/courseware/repo/scripts/backup_database.py \
  /srv/courseware/data/db.sqlite3 /srv/courseware/backups/db-$stamp.sqlite3
sudo tar -C /srv/courseware -czf /srv/courseware/backups/data-$stamp.tar.gz \
  data/uploads data/traces
```

备份脚本使用 SQLite 在线备份接口，目标文件必须不存在；成功时输出 `integrity_check=ok`、空外键检查结果与 SHA-256，权限为 0600。备份后把数据库、`uploads`、`traces` 和同版应用保存到同一份归档记录中，并记录 `git rev-parse HEAD`（工作树需另记未提交状态）。

恢复演练先复制到一个新的隔离目录，不要直接覆盖正式库：将备份数据库放为 `<restore>/db.sqlite3`，恢复同版的 `uploads`、`traces` 与应用内容，然后用同一 `.env` 的安全副本将 `DJANGO_DB_PATH`、`COURSEWARE_ROOT`、`TRACE_DIR` 指向 `<restore>`，执行 `manage.py check`、`manage.py migrate --check`、`manage.py check_admin_access` 与 `evaluate_course` 抽样复算。确认账号、课件、作答、Trace 和权限与备份前一致后，才恢复服务或切换正式路径。撤回原备份时使用匹配的同版应用；不要用 pytest 直接连接正式数据库。

### 目标机仍需执行

- 用实际 Caddy 配置验证 HTTPS 证书、`/static/*` 收集结果、上传原件不可经静态路径访问，并以 `https` 来源验证 Secure Cookie 与 CSRF。
- 在 systemd 服务用户下执行迁移、管理员初始化、静态收集和 `check_admin_access`，验证 Gunicorn、建库 Worker 与在线 Worker 的启动/重启及日志。
- 在真实浏览器从第二台设备完成登录、上传、教师轮询、学生无脚本表单与跨班/本人数据隔离。
- 按[测试报告 §15](../docs/测试报告.md#15-r4-验证记录)记录服务器 P1-04 的 TC-P1-04-02 与 D5 数据；D5 未确认前不得标为通过或把本地 30 人试测当作生产容量。
- 在获得明确授权后，用真实模型完成双格式样本与约 10 题人工语义抽检；保留 Token、重试、失败和估算成本，并在测试报告 §19 补充人工签认。

R8 本地验收未提交、未上传，真实 API 密钥未写入仓库、文档、测试夹具或日志。
