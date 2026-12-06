#!/usr/bin/env bash
set -euo pipefail

# SteamNest 京东云 2C2G 一次性初始化脚本（幂等，可重复执行）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="/srv/steamnest"

echo "=== [1/5] 检查并配置 2G Swap ==="
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
free -h

echo "=== [2/5] 检查并安装 Docker / Compose 插件 ==="
if ! command -v docker >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update
    apt-get install -y ca-certificates curl gnupg git
  else
    yum install -y yum-utils curl git
  fi
  curl -fsSL https://get.docker.com | sh -s -- --mirror Aliyun
  systemctl enable --now docker
fi
docker --version
docker compose version

echo "=== [3/5] 配置 Docker 国内镜像加速 ==="
mkdir -p /etc/docker
if [ ! -f /etc/docker/daemon.json ]; then
  cat << 'EOF' > /etc/docker/daemon.json
{
  "registry-mirrors": [
    "https://docker.m.daocloud.io",
    "https://docker.1panel.live",
    "https://hub.rat.dev"
  ],
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
EOF
  systemctl daemon-reload
  systemctl restart docker
fi

echo "=== [4/5] 创建部署目录并设置 UID 10001 权限 ==="
mkdir -p \
  "${BASE_DIR}/repo" \
  "${BASE_DIR}/web" \
  "${BASE_DIR}/admin-web" \
  "${BASE_DIR}/data" \
  "${BASE_DIR}/avatars/users" \
  "${BASE_DIR}/avatars/providers" \
  "${BASE_DIR}/awards-media" \
  "${BASE_DIR}/secrets"

chown -R 10001:10001 "${BASE_DIR}/data" "${BASE_DIR}/avatars"
chmod 755 "${BASE_DIR}" "${BASE_DIR}/web" "${BASE_DIR}/admin-web" "${BASE_DIR}/avatars" "${BASE_DIR}/awards-media"
chmod 700 "${BASE_DIR}/secrets"

echo "=== [5/5] 初始化默认机密占位文件 ==="
if [ ! -f "${BASE_DIR}/secrets/.env" ]; then
  if [ -f "${SCRIPT_DIR}/.env.test.example" ]; then
    cp "${SCRIPT_DIR}/.env.test.example" "${BASE_DIR}/secrets/.env"
  else
    touch "${BASE_DIR}/secrets/.env"
  fi
  chmod 600 "${BASE_DIR}/secrets/.env"
  echo "[提示] 已生成默认 ${BASE_DIR}/secrets/.env，请稍后填入真实 Steam / 支付宝沙箱配置。"
fi

if [ ! -f "${BASE_DIR}/secrets/ServiceAccount.json" ]; then
  echo '{}' > "${BASE_DIR}/secrets/ServiceAccount.json"
  chown 10001:10001 "${BASE_DIR}/secrets/ServiceAccount.json"
  chmod 600 "${BASE_DIR}/secrets/ServiceAccount.json"
  echo "[提示] 已生成占位 ${BASE_DIR}/secrets/ServiceAccount.json，需要服务账号时请覆盖上传。"
fi

if [ ! -f "${BASE_DIR}/secrets/admin.htpasswd" ]; then
  BASIC_USER="${ADMIN_BASIC_USER:-opsadmin}"
  BASIC_PASS="${ADMIN_BASIC_PASS:-$(openssl rand -hex 8)}"
  docker run --rm httpd:2.4-alpine htpasswd -nbB "${BASIC_USER}" "${BASIC_PASS}" > "${BASE_DIR}/secrets/admin.htpasswd"
  chmod 644 "${BASE_DIR}/secrets/admin.htpasswd"
  echo "============================================================"
  echo "[重要] 已生成管理后台 BasicAuth 账号（仅显示这一次，请保存）："
  echo "  用户名: ${BASIC_USER}"
  echo "  密  码: ${BASIC_PASS}"
  echo "  地  址: http://117.72.29.107:8080/ops/admin.html"
  echo "============================================================"
fi

echo "=== 初始化完成 ==="
