#!/usr/bin/env bash
# Ubuntu 24.04 LTS（x86_64）初始化与部署前检查脚本（成员甲维护）
set -euo pipefail

APP_ROOT="/srv/courseware"
REPO_DIR="${APP_ROOT}/repo"
VENV_DIR="${APP_ROOT}/venv"

echo "=== 1. 检查磁盘可用空间（建议 >= 10GB）==="
df -h / "${APP_ROOT}" 2>/dev/null || df -h / .

echo "=== 2. 检查 Python 3.12 与系统依赖 ==="
python3 --version

echo "=== 3. 创建数据与私有课件目录 ==="
sudo install -d -m 0750 -o www-data -g www-data "${APP_ROOT}/data" "${APP_ROOT}/data/uploads" "${APP_ROOT}/data/traces" "${APP_ROOT}/backups" "${APP_ROOT}/logs"
sudo install -d -m 0755 "${APP_ROOT}/staticfiles"
sudo chown -R www-data:www-data "${APP_ROOT}/data" "${APP_ROOT}/backups" "${APP_ROOT}/logs" "${APP_ROOT}/staticfiles"
sudo chmod 750 "${APP_ROOT}/data" "${APP_ROOT}/data/traces" "${APP_ROOT}/logs" "${APP_ROOT}/data/uploads" "${APP_ROOT}/backups"

echo "=== 4. 初始化虚拟环境并安装依赖 ==="
# Keep the runtime readable to www-data without granting it write access.
(
  umask 0022
  if [ ! -d "${VENV_DIR}" ]; then
    python3 -m venv "${VENV_DIR}"
  fi
  "${VENV_DIR}/bin/pip" install --upgrade pip
  "${VENV_DIR}/bin/pip" install -r "${REPO_DIR}/requirements.txt"
)
sudo -u www-data "${VENV_DIR}/bin/python" -c 'import django, gunicorn'
sudo -u www-data "${VENV_DIR}/bin/gunicorn" --version

echo "=== 5. 检查本地 HTMX 静态依赖 ==="
test -f "${REPO_DIR}/app/ui/static/vendor/htmx/htmx.min.js"
test -f "${REPO_DIR}/app/ui/static/vendor/htmx/LICENSE"
test -f "${REPO_DIR}/app/ui/static/vendor/htmx/PROVENANCE.json"
echo "本地 HTMX 2.0.4、许可证与来源记录已存在；部署时仍需执行 collectstatic。"

echo "=== 6. 安装 systemd 服务（Caddyfile 按手册单独配置） ==="
sudo cp "${REPO_DIR}/deploy/gunicorn.service" /etc/systemd/system/
sudo cp "${REPO_DIR}/deploy/courseware-worker.service" /etc/systemd/system/
sudo cp "${REPO_DIR}/deploy/courseware-online.service" /etc/systemd/system/
sudo systemctl daemon-reload

echo "初始化完成。下一步："
echo "  1) cp ${REPO_DIR}/deploy/.env.example ${APP_ROOT}/.env 并填入真实密钥"
echo "  2) 按 README 检查生产配置、迁移、创建管理员并运行 check_admin_access"
echo "  3) sudo systemctl enable --now gunicorn courseware-worker courseware-online caddy"
