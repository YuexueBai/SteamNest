# SteamNest 京东云线上发布 Runbook

> 发版、热更新、回滚、排障只认本文件。新会话可直接按本文执行；命令格式兼容 CMD 与 Windows PowerShell 5.1。

## 一、环境事实

| 项目 | 值 |
| --- | --- |
| 云主机 | 京东云北京轻量云主机 `lavm-i0h4jp6su4`（2C2G / Ubuntu 24.04） |
| 公网入口 | `http://117.72.29.107:8080/`；管理后台 `http://117.72.29.107:8080/ops/admin.html` |
| SSH | `root@117.72.29.107`（密码登录，无免密私钥；AI 沙盒无外网/密码，命令交由用户本地执行） |
| 本地后端 | `E:\projects2\SteamNest`；venv：`E:\projects2\SteamNest\.venv\Scripts\python.exe` |
| 本地前端 | `E:\projects2\SteamNestFrontEnd` |
| 线上环境文件 | `E:\projects2\SteamNest\.env.jdcloud.local`（已 gitignore，必须 UTF-8 + LF） |
| 服务账号文件 | `E:\projects2\SteamNest\backend\config\ServiceAccount.json`（已 gitignore） |
| 发布包 | `E:\projects2\SteamNest\steamnest-release.tar.gz`（`deploy/pack-release.ps1` 生成，自动排除敏感文件） |

服务器目录（`/srv/steamnest`）：

- `repo/` 后端源码与部署脚本；`web/` 用户端 `dist/`；`admin-web/` 管理后台；`awards-media/` 荣誉图标
- `data/app.db`（SQLite，属主 `10001:10001`）；`avatars/`（UID 10001）
- `secrets/.env`（600）；`secrets/ServiceAccount.json`（10001，600）；`secrets/admin.htpasswd`；`secrets/proxy/nodes.yaml`

基础 2 个容器：`steamnest-nginx`（8080→80）、`steamnest-backend`（内网 8000，UID 10001）。启用代理后增加第 3 个 `steamnest-proxy`（mihomo，仅内网 `http://proxy:7890`）。代理分流：`steamcommunity.com` / `store.steampowered.com` / `login.steampowered.com`；`checkout.steampowered.com`、`api.steampowered.com`、支付宝、QQ 邮箱直连。启用代理时后端 `.env` 必须设置 `STEAM_HTTP_PROXY=http://proxy:7890` 与 `STEAM_PROXY_HOSTS=steamcommunity.com,store.steampowered.com,login.steampowered.com`。

生产 `.env` 检查项：`CORS_ALLOWED_ORIGINS=` 必须为空（用户端与管理后台同源部署）；确需跨域时只填精确 origin，禁止 `*`。

## 二、发版 SOP

**Step 1 确认范围**

```cmd
git -C E:\projects2\SteamNest status --short
git -C E:\projects2\SteamNestFrontEnd status --short
```

- 类型 A（后端和/或前端）：完整流程。
- 类型 B（仅后端）：打包加 `-SkipFrontendBuild`。
- 类型 C（仅 `.env` / `ServiceAccount.json` / 代理节点）：跳到第三节热更新。

**Step 2 本地验证**

```powershell
E:\projects2\SteamNest\.venv\Scripts\python.exe -m unittest discover -s E:\projects2\SteamNest\backend\tests -p "test_*.py"
```

涉及前端时确认 `npm run type-check` / `npm run build` 通过。改 `.env.jdcloud.local` 或 `deploy/*.sh|*.yaml` 时确保 UTF-8 无 BOM + LF。

**Step 3 数据库变更检查**

本次若改 `backend/app/core/models.py` 或迁移逻辑，在上线命令前先执行第四节备份。

**Step 4 本机打包**

```powershell
powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1
```

仅后端改动：末尾加 `-SkipFrontendBuild`。确认输出 `打包完成: ...steamnest-release.tar.gz`。

**Step 5 上线**

```cmd
scp E:\projects2\SteamNest\steamnest-release.tar.gz root@117.72.29.107:/tmp/steamnest-release.new.tar.gz
ssh root@117.72.29.107 "if [ -f /tmp/steamnest-release.tar.gz ]; then mv -f /tmp/steamnest-release.tar.gz /tmp/steamnest-release.tar.gz.prev; fi && mv -f /tmp/steamnest-release.new.tar.gz /tmp/steamnest-release.tar.gz && rm -rf /srv/steamnest/release && mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh"
```

若同时改了线上 `.env`，在 `ssh` 前多执行一行：

```cmd
scp E:\projects2\SteamNest\.env.jdcloud.local root@117.72.29.107:/srv/steamnest/secrets/.env
```

`jdcloud-deploy.sh` 会同步源码/前端/图标/Compose/代理配置，修正权限，重建 backend（存在 `nodes.yaml` 时一并维护 proxy），重载 nginx 刷新 upstream IP，并检查 `/health`、资源水位与 `steamcommunity.com` 连通性。

## 三、配置热更新（无需重新打包）

```cmd
:: 1. 仅 .env
scp E:\projects2\SteamNest\.env.jdcloud.local root@117.72.29.107:/srv/steamnest/secrets/.env
ssh root@117.72.29.107 "chmod 600 /srv/steamnest/secrets/.env && docker compose -f /srv/steamnest/docker-compose.test.yml -f /srv/steamnest/docker-compose.proxy.yml up -d --force-recreate backend && docker exec steamnest-nginx nginx -s reload && sleep 3 && curl -fsS http://127.0.0.1:8080/health && echo"

:: 2. 仅 ServiceAccount.json
scp E:\projects2\SteamNest\backend\config\ServiceAccount.json root@117.72.29.107:/srv/steamnest/secrets/ServiceAccount.json
ssh root@117.72.29.107 "chown 10001:10001 /srv/steamnest/secrets/ServiceAccount.json && chmod 600 /srv/steamnest/secrets/ServiceAccount.json && docker compose -f /srv/steamnest/docker-compose.test.yml -f /srv/steamnest/docker-compose.proxy.yml up -d --force-recreate backend && docker exec steamnest-nginx nginx -s reload && sleep 3 && curl -fsS http://127.0.0.1:8080/health && echo"

:: 3. 代理订阅（把 你的订阅链接 替换为真实 Clash 订阅）
ssh root@117.72.29.107 "mkdir -p /srv/steamnest/secrets/proxy && curl -fsSL -A 'clash.meta' '你的订阅链接' -o /srv/steamnest/secrets/proxy/nodes.yaml && chmod 600 /srv/steamnest/secrets/proxy/nodes.yaml && docker compose -f /srv/steamnest/docker-compose.test.yml -f /srv/steamnest/docker-compose.proxy.yml up -d proxy && sleep 5 && docker compose -f /srv/steamnest/docker-compose.test.yml exec -T backend python -c 'import app.integrations.steam.store as ss; print(len(ss.fetch_featured_games()))'"

:: 4. 分流规则
scp E:\projects2\SteamNest\deploy\mihomo-community-only.yaml root@117.72.29.107:/srv/steamnest/mihomo-community-only.yaml
ssh root@117.72.29.107 "docker restart steamnest-proxy && sleep 4 && docker logs --tail=20 steamnest-proxy"
```

## 四、备份与回滚

```cmd
ssh root@117.72.29.107 "cp /srv/steamnest/data/app.db /srv/steamnest/data/app.db.bak.$(date +%Y%m%d-%H%M%S) && ls -lh /srv/steamnest/data/app.db*"
ssh root@117.72.29.107 "rm -rf /srv/steamnest/release && mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz.prev -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh"
```

## 五、排障速查

```cmd
ssh root@117.72.29.107 "docker ps -a; echo ===backend===; docker logs --tail=200 steamnest-backend 2>&1 | grep -v '/health' | tail -n 30; echo ===nginx===; docker logs --tail=100 steamnest-nginx 2>&1 | grep -v '/health' | tail -n 20; echo ===proxy===; docker logs --tail=20 steamnest-proxy 2>&1"
ssh root@117.72.29.107 "docker compose -f /srv/steamnest/docker-compose.test.yml exec -T backend python -c 'import app.integrations.steam.store as ss, app.integrations.steam.accounts as sa; print(len(ss.fetch_featured_games()), sa.cached_wallet_balance(sa.resolve_account(None), refresh=True))'"
```

## 六、红线

1. **重建 backend 后必须重载 Nginx**：容器 IP 会变化，不 reload 会持续 502。
2. **ServiceAccount.json 属主必须是 `10001:10001`**，且单文件挂载覆盖后必须 `--force-recreate backend`。
3. **不要上传本地 `.env`**：本地含 `127.0.0.1` 回调与 CRLF；线上只维护 `.env.jdcloud.local`。
4. **北京机房分流**：历史实测 `api/store/login/checkout` 均可直连，但 `steamcommunity.com` 被阻断、`store.steampowered.com` 间歇超时 20s+。线上策略因此让 `steamcommunity.com,store.steampowered.com,login.steampowered.com` 走代理，`checkout/api/支付宝/QQ 邮箱` 直连；`.env` 的 `STEAM_HTTP_PROXY` 必须是 `http://proxy:7890`，且 `STEAM_PROXY_HOSTS` 与 `mihomo-community-only.yaml` 保持一致。代码默认值仍是仅代理 `steamcommunity.com`，这是本地/直连部署的安全缺省。
5. **CMD / PowerShell 5.1 兼容**：不用 `&&` 拼接多条本地命令；远程命令外层双引号、内层单引号。
6. **保留可回滚旧包**：先上传 `.new`，再由服务器原子轮转为 `.prev`。
