# 京东云首次部署（控制台 / WebTerminal 版）

> 适用：首次在一台干净的 Ubuntu 24.04 轻量云主机上部署，且不希望在本机配置 SSH 密钥。
> 日常发版、热更新、回滚与排障统一按 [`jdcloud-release-runbook.md`](jdcloud-release-runbook.md) 执行。
> 服务器上的 Compose、Nginx、初始化脚本以 [`deploy/`](../deploy/) 目录为唯一来源，本文件不再复制配置内容。

## 1. 前置条件

- 2C2G 及以上、Ubuntu 24.04，已放行 TCP `8080`（轻量云主机在「防火墙」，CVM 在「安全组」）。
- 本机安装 Git for Windows / PowerShell 5.1、Node.js（构建用户端时需要）。
- 用户端 `SteamNestFrontEnd` 可构建，服务账号 Cookie 与支付宝配置已准备好。

## 2. 本机打包

```powershell
powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1
```

产物：`E:\projects2\SteamNest\steamnest-release.tar.gz`。脚本会自动排除 `.env`、`ServiceAccount.json`、`app.db` 等敏感/本地文件，并把 `deploy/*.sh` 规范为 LF。

仅改后端、复用现有用户端 `dist/` 时加 `-SkipFrontendBuild`。

## 3. 上传并部署

1. 京东云控制台 → 轻量云主机 → 远程连接 → WebTerminal 登录。
2. 通过 WebTerminal 文件上传，把 `steamnest-release.tar.gz` 放到 `/tmp/`。
3. 执行：

```bash
mkdir -p /srv/steamnest/release
tar -xzf /tmp/steamnest-release.tar.gz -C /srv/steamnest/release
bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh
```

`jdcloud-deploy.sh` 首次运行会自动调用 `jdcloud-init.sh` 完成：2G Swap、Docker + Compose、镜像加速、`/srv/steamnest` 目录与 UID `10001` 权限、BasicAuth 密码生成；随后同步源码/静态资源、构建并启动容器、重载 Nginx、检查 `/health`。

## 4. 写入机密配置

```bash
# 线上环境变量（权限 600）
vi /srv/steamnest/secrets/.env
chmod 600 /srv/steamnest/secrets/.env

# 服务账号 Cookie（属主必须是容器 UID 10001）
vi /srv/steamnest/secrets/ServiceAccount.json
chown 10001:10001 /srv/steamnest/secrets/ServiceAccount.json
chmod 600 /srv/steamnest/secrets/ServiceAccount.json

docker compose -f /srv/steamnest/docker-compose.test.yml up -d --force-recreate backend
docker exec steamnest-nginx nginx -s reload
```

`.env` 至少确认：`STEAM_API_KEY`、`STEAM_AWARD_ACCOUNT_CONFIG=/run/secrets/ServiceAccount.json`、支付宝正式/沙箱配置、`STEAM_ADMIN_TOKEN`、`MAIL_MODE`、两个最终交货开关。变量清单与默认值见仓库 `.env.example` 与 `backend/app/core/config.py`。

## 5. 创建管理员与验收

```bash
docker compose -f /srv/steamnest/docker-compose.test.yml exec backend \
  python -m app.cli.admin_cli create-admin admin
```

| 验收项 | 预期 |
| --- | --- |
| `http://<公网IP>:8080/health` | `{"status":"ok"}` |
| `/ops/admin.html` | 先 BasicAuth，登录后可切换 `game_shop` / `community_rewards` |
| 注册流程 | `MAIL_MODE=console` 时在 backend 日志看到 6 位验证码 |
| Steam 绑定预览 | 正常返回昵称与头像 |
| 支付宝沙箱 | notify 返回 200，订单变 `paid`；真实交付开关为 false 时跳过 Steam 扣款 |
| `docker stats --no-stream` | 基础 2 个容器约 200–350 MB；启用代理后为 3 个容器 |

> 可选代理：只有存在 `/srv/steamnest/secrets/proxy/nodes.yaml` 时，`jdcloud-deploy.sh` 才会启用第 3 个 `steamnest-proxy`。首次启用先 `mkdir -p /srv/steamnest/secrets/proxy` 并放入订阅，然后把 `.env` 的 `STEAM_HTTP_PROXY` 设为 `http://proxy:7890`、`STEAM_PROXY_HOSTS` 设为 `steamcommunity.com,store.steampowered.com,login.steampowered.com`，再重建 backend。

## 6. 常见问题

- `PermissionError: /data/app.db` / `/data/avatars`：宿主机目录属主不是 `10001:10001`。
- 支付宝付款成功但订单未变 `paid`：检查防火墙 8080、`ALIPAY_NOTIFY_URL`、支付宝公钥（必须是「支付宝公钥」而非应用公钥）、Nginx 是否收到 `/payments/alipay/notify`。
- `/ops/admin.html` 404：确认 `/srv/steamnest/admin-web/admin.html` 存在。
- Steam 接口 502/504：先按 runbook 第六节确认北京机房分流与 `STEAM_HTTP_PROXY`。
