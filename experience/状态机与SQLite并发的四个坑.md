# 质量整改与建库并发的四个坑（2026-12-28）

## 坑

1. **只靠 `status == "active"` 过滤会造成退回变式死链**：教师退回某道已分配的变式题后，外层查询跳过该题生成了新变式 `v2`，但内层复查仍按 `consumed=False` 返回旧分配 `v1`，导致 `v2` 被丢弃、学生点击 `v1` 命中 404，生成失败时旧分配还会挡住 `BLOCKED`。
2. **回访答错重开时把当前已消费分配同时标为 `revoked=True`**：整改期间补写 HTTP 回访回归时发现，重放已消费分配预期返回 409 却得到 404，根因是重开逻辑未排除当前刚刚消费的分配，导致同一行同时处于 `consumed=True` 与 `revoked=True` 矛盾态。
3. **跨块单锚点拼接制造“假完整”证据**：相邻两块拼接命中后若只保存首块的末尾偏移，却标为 `normalized`，切片还原只能得到前半句，无法支撑「可回放完整引文」承诺。
4. **多 Worker 启动与迟到回写缺少执行身份保护**：第二个 Worker 或 `--once` 启动时无条件将所有 `running` 标为 `interrupted`，会把正在执行的正常任务误杀；回写结果不校验持有者，旧任务迟到完成会覆盖重试后的新结果。
5. **Windows 慢速 `TEMP` 目录导致 SQLite 误报 `unable to open database file`（“在我电脑上好好的”）**：队友本地实测 `C:\Users\whw05\AppData\Local\Temp` 创建单个临时文件（`mkstemp`）耗时超过 120 秒（对比另一开发机仅 678 个条目、`listdir` 2.94 ms）。SQLite 默认 `temp_store=FILE`，在 Worker 批量写原文块与题目时借道系统 `TEMP` 失败，却抛出极易误导为“主库损坏 / API Key 错误”的 `unable to open database file`。顺带排查出两处同源隐患：Worker 互斥锁建在 `tempfile.gettempdir()` 下、Django 默认超过 2.5 MB 的上传文件会经 `TemporaryFileUploadHandler` 落盘到 `TEMP`。

## 有效做法

- **区分“已消费”与“已撤销”，下沉数据库唯一约束**：为 `VariantAssignment` 增加 `revoked` 标志及同轮唯一有效分配部分约束（`consumed=False, revoked=False`）；退回题目同事务撤销未消费分配，重开时严格排除当前已消费分配；补写迁移 `0003_review_integrity` 清理存量数据并用 `scripts/verify_review_migration.py` 在临时文件库验证 WAL 与 `integrity_check`。
- **单锚点契约下宁拒不假**：在引入多段锚点契约前，`anchors.locate_quote()` 拒绝无法在单块内完整还原的跨块引文，保证进入学生端的每条引文都可精确回放。
- **进程互斥锁 + 条件认领 + `run_token` 执行代号**：常驻与 `--once` 共享本机互斥锁，认领任务时生成唯一 `run_token`，进度更新、块写入与最终提交均核对当前 `running` 状态和 `run_token`，旧代号回写直接抛 `StaleBuildRun`。
- **先写临时文件库演练再动正式环境**：任何含数据修复的迁移（`RunPython`）都必须先在独立临时文件库构造历史脏数据跑通升级与回查，不直接对既有学习库试错。
- **三层消除对宿主机慢速 `TEMP` 目录的隐式依赖**：
  1. 在 `app/db/signals.py` 的 `_PRAGMAS` 中新增 `PRAGMA temp_store=MEMORY;`，让 SQLite 临时排序、索引维护与事务中间区走内存（主库仍由 WAL 持久化落盘）；
  2. 在 `app/worker/runner.py` 中将文件库的 Worker 互斥锁 `.course-build-*.lock` 放到数据库同目录（支持 `BUILD_WORKER_LOCK_DIR` 覆盖，内存库才回退至系统 `TEMP`）；
  3. 在 `config/settings.py` 将 `FILE_UPLOAD_MAX_MEMORY_SIZE` 默认调至 16 MB（环境变量 `DJANGO_UPLOAD_MAX_MEMORY_BYTES` 可配），让常规 PDF/PPTX 课件免于落盘到系统 `TEMP` 目录。

## 被否掉的方案

- 继续保留「只查 `consumed=False`」的分配查询逻辑，仅在视图层捕获 404 后补提示。
- 允许教师在抽检页面直接把 `needs_review` 题目点成 `active`（会被四选项完全相同的脏题绕过确定性校验器）。
- 用单块末尾偏移冒充跨块完整引文，或仅靠 `if status == "running"` 在事务外做并发抢占。
- 在缺乏一致性备份的情况下直接删除现有 SQLite 数据库重建或仅靠反向迁移回滚。
- 遇到 `unable to open database file` 时盲目怀疑 API Key、重装 Python 或反复删库重建，未排查宿主机 `TEMP` 目录 I/O 与 SQLite `temp_store` 默认行为。
