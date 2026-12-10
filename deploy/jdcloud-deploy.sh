#!/usr/bin/env bash
set -euo pipefail

# SteamNest 京东云 2C2G 一键部署/更新脚本
# 既支持从发布包 /srv/steamnest/release 执行，也支持直接在 /srv/steamnest/repo 执行。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_REPO="$(cd "${SCRIPT_DIR}/.." && pwd)"
RELEASE_ROOT="$(cd "${SOURCE_REPO}/.." && pwd)"
BASE_DIR="/srv/steamnest"

# 若尚未初始化（缺 Docker 或 secrets 目录），自动先跑一次初始化脚本
if ! command -v docker >/dev/null 2>&1 || [ ! -f "${BASE_DIR}/secrets/admin.htpasswd" ]; then
  bash "${SCRIPT_DIR}/jdcloud-init.sh"
fi

echo "=== [1/4] 同步后端代码与管理后台 ==="
if [ "${SOURCE_REPO}" != "${BASE_DIR}/repo" ]; then
  rm -rf "${BASE_DIR}/repo/backend" "${BASE_DIR}/repo/frontend" "${BASE_DIR}/repo/deploy"
  mkdir -p "${BASE_DIR}/repo"
  cp -a "${SOURCE_REPO}/backend" "${BASE_DIR}/repo/"
  cp -a "${SOURCE_REPO}/frontend" "${BASE_DIR}/repo/"
  cp -a "${SOURCE_REPO}/deploy" "${BASE_DIR}/repo/"
fi

rm -rf "${BASE_DIR}/admin-web"/*
cp -a "${BASE_DIR}/repo/frontend/." "${BASE_DIR}/admin-web/"
cp "${BASE_DIR}/repo/deploy/docker-compose.test.yml" "${BASE_DIR}/docker-compose.test.yml"
cp "${BASE_DIR}/repo/deploy/docker-compose.proxy.yml" "${BASE_DIR}/docker-compose.proxy.yml"
cp "${BASE_DIR}/repo/deploy/mihomo-community-only.yaml" "${BASE_DIR}/mihomo-community-only.yaml"
cp "${BASE_DIR}/repo/deploy/nginx-allinone.conf" "${BASE_DIR}/nginx-allinone.conf"

echo "=== [2/4] 同步用户端前端与荣誉图标 ==="
if [ -d "${RELEASE_ROOT}/web" ] && [ -f "${RELEASE_ROOT}/web/index.html" ]; then
  rm -rf "${BASE_DIR}/web"/*
  cp -a "${RELEASE_ROOT}/web/." "${BASE_DIR}/web/"
  echo "[ok] 已更新用户端静态文件 -> ${BASE_DIR}/web"
else
  echo "[提示] 未在 ${RELEASE_ROOT}/web 发现新前端产物，保留现有 ${BASE_DIR}/web"
fi

if [ -d "${RELEASE_ROOT}/awards-media" ] && [ -n "$(ls -A "${RELEASE_ROOT}/awards-media" 2>/dev/null || true)" ]; then
  rm -rf "${BASE_DIR}/awards-media"/*
  cp -a "${RELEASE_ROOT}/awards-media/." "${BASE_DIR}/awards-media/"
  echo "[ok] 已更新社区荣誉图标 -> ${BASE_DIR}/awards-media"
fi

chown -R 10001:10001 "${BASE_DIR}/data" "${BASE_DIR}/avatars" "${BASE_DIR}/secrets/ServiceAccount.json"
chmod 600 "${BASE_DIR}/secrets/.env" "${BASE_DIR}/secrets/ServiceAccount.json"

echo "=== [3/4] 构建并启动 Docker 容器（Nginx + FastAPI） ==="
cd "${BASE_DIR}"
COMPOSE_ARGS=(-f docker-compose.test.yml)
STATS_CONTAINERS=(steamnest-backend steamnest-nginx)
if [ -f "${BASE_DIR}/secrets/proxy/nodes.yaml" ]; then
  chmod 600 "${BASE_DIR}/secrets/proxy/nodes.yaml"
  COMPOSE_ARGS+=(-f docker-compose.proxy.yml)
  STATS_CONTAINERS+=(steamnest-proxy)
  echo "[ok] 检测到 ${BASE_DIR}/secrets/proxy/nodes.yaml，自动启用社区专用内网代理容器 steamnest-proxy"
fi
docker compose "${COMPOSE_ARGS[@]}" up -d --build
# backend 重建后可能分配到新 Docker 内网 IP，重载 nginx 刷新 upstream DNS 缓存
docker exec steamnest-nginx nginx -s reload 2>/dev/null || true

echo "=== [4/4] 健康检查与资源水位 ==="
for i in $(seq 1 20); do
  if curl -fsS --max-time 3 http://127.0.0.1:8080/health >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

echo "--- GET /health ---"
curl -fsS http://127.0.0.1:8080/health && echo
echo "--- docker compose ps ---"
docker compose "${COMPOSE_ARGS[@]}" ps
echo "--- docker stats ---"
docker stats --no-stream "${STATS_CONTAINERS[@]}"

if [ -f "${BASE_DIR}/secrets/proxy/nodes.yaml" ]; then
  echo "--- 社区代理连通性测试（仅 steamcommunity.com 走内网代理） ---"
  sleep 4
  docker compose "${COMPOSE_ARGS[@]}" exec -T backend python -c '
from app.framework.http_client import http_gateway
r = http_gateway.request("GET", "https://steamcommunity.com/", timeout=15)
print("[ok] steamcommunity.com -> HTTP", r.status, r.url)
' || echo "[警告] steamcommunity.com 代理暂未就绪，可执行 docker logs --tail=30 steamnest-proxy 查看节点测速情况"
fi

echo ""
echo "部署完成！访问入口："
echo "  用户端首页: http://117.72.29.107:8080/"
echo "  管理后台:   http://117.72.29.107:8080/ops/admin.html"
echo "  首次创建后台管理员命令:"
echo "    docker compose -f /srv/steamnest/docker-compose.test.yml exec backend python -m app.cli.admin_cli create-admin admin"
