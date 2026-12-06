# SteamNest 京东云线上发布执行手册（AI / 人工通用 Runbook）

> **用途**：当有新代码（后端、前端或配置）需要发布到京东云测试/线上环境时，直接把本文件交给新会话的 AI（例如说「按 `docs/jdcloud-release-runbook.md` 把最新代码上线」），AI 即可按标准流程完成本地测试、打包，并输出可直接复制执行的上线与验收命令。

---

## 一、环境与架构事实（新上下文必读）

| 项目 | 值 |
| :--- | :--- |
| 云主机实例 | 京东云北京轻量云主机 `lavm-i0h4jp6su4`（2C2G / Ubuntu 24.04） |
| 公网入口 | `http://117.72.29.107:8080/`（管理后台 `http://117.72.29.107:8080/ops/admin.html`） |
| SSH 地址 | `root@117.72.29.107`（密码登录，**无免密私钥**；AI 沙盒内无外网与密码，不可直接 SSH，须生成命令交由用户在本地终端执行） |
| 本地后端仓库 | `E:\projects2\SteamNest`（Python venv：`E:\projects2\SteamNest\.venv\Scripts\python.exe`） |
| 本地前端仓库 | `E:\projects2\SteamNestFrontEnd` |
| 本地线上环境文件 | `E:\projects2\SteamNest\.env.jdcloud.local`（已被 `.gitignore` 忽略，Linux LF 换行） |
| 本地服务账号文件 | `E:\projects2\SteamNest\backend\config\ServiceAccount.json`（已被 `.gitignore` 忽略） |
| 本地单文件发布包 | `E:\projects2\SteamNest\steamnest-release.tar.gz`（由 `deploy/pack-release.ps1` 生成，自动排除 `.env` / `ServiceAccount.json` / `app.db`） |

### 服务器目录与容器拓扑（`/srv/steamnest`）

- `/srv/steamnest/repo/`：后端源码、管理后台源码与部署脚本
- `/srv/steamnest/web/`：用户端前端 Vite 构建产物 `dist/`（Nginx 直出）
- `/srv/steamnest/admin-web/`：管理后台静态页（`/ops/` + BasicAuth）
- `/srv/steamnest/awards-media/`：社区荣誉图标静态资源
- `/srv/steamnest/data/app.db`：SQLite 持久化数据库（属主 `10001:10001`）
- `/srv/steamnest/avatars/`：本地头像缓存（属主 `10001:10001`）
- `/srv/steamnest/secrets/.env`：线上环境变量（权限 `600`）
- `/srv/steamnest/secrets/ServiceAccount.json`：Steam 服务账号凭据（属主 `10001:10001`，权限 `600`）
- `/srv/steamnest/secrets/admin.htpasswd`：管理后台与 `/docs` 的 Nginx BasicAuth 文件（权限 `644`）
- `/srv/steamnest/secrets/proxy/nodes.yaml`：Clash / Mihomo 节点订阅文件（权限 `600`，存在时自动启用内网代理容器）

**运行中的 3 个容器**：
1. `steamnest-nginx`（端口 `8080 -> 80`）：统一入口 + 静态资源 + 反向代理
2. `steamnest-backend`（内部 `8000`，UID `10001`）：FastAPI 单进程 + L1 内存缓存 + SQLite
3. `steamnest-proxy`（`metacubex/mihomo:latest`，**不暴露宿主机端口**，仅容器内网 `http://proxy:7890`）：仅承接 `steamcommunity.com`、`store.steampowered.com`、`login.steampowered.com`；`checkout.steampowered.com`、`api.steampowered.com`、支付宝、QQ 邮箱全部北京直连。

---

## 二、AI 执行 SOP（发版标准流程）

当用户说「上线新代码 / 发版」时，AI 按以下顺序执行，**前 4 步由 AI 在本机自动完成，第 5 步输出命令交由用户在本机终端执行**：

### Step 1：确认改动范围
在两个仓库检查改动状态，确定属于哪类发布：
- `git -C E:\projects2\SteamNest status --short`
- `git -C E:\projects2\SteamNestFrontEnd status --short`

判断发布类型：
- **类型 A（常规代码上线：改了后端和/或前端）** → 走 Step 2–5 完整流程；
- **类型 B（仅改了后端，未改 `SteamNestFrontEnd`）** → Step 4 打包时加 `-SkipFrontendBuild` 跳过前端编译；
- **类型 C（仅改了线上配置：`.env` / `ServiceAccount.json` / 代理节点）** → 跳过打包，直接跳到「第三节：配置热更新」。

### Step 2：本地自动化验证（不可跳过）
1. **如有后端改动**，运行后端单元测试：
   ```powershell
   E:\projects2\SteamNest\.venv\Scripts\python.exe -m unittest discover -s E:\projects2\SteamNest\backend\tests -p "test_*.py"
   ```
2. **如有前端改动**，确认依赖完整且构建通过（`pack-release.ps1` 内部也会执行 `npm run build`，若需单独类型检查可先跑 `npm run type-check` / `npm run build`）。
3. **如涉及 `.env.jdcloud.local` 或 `deploy/*.sh` / `deploy/*.yaml` 改动**，确保全部为 **UTF-8（无 BOM）+ LF 换行**，防止 Linux 容器读入 `\r`。

### Step 3：检查是否涉及数据库结构变更
如果本次改动修改了 `backend/app/models.py`（新增表/列或迁移脚本），在 Step 5 的上线命令前**务必附带 SQLite 备份命令**（见第四节）。

### Step 4：本机一键打包
- **前后端均更新 / 含前端改动**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1
  ```
- **仅后端改动（复用现有前端 `dist/`）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1 -SkipFrontendBuild
  ```
确认输出 `打包完成: E:\projects2\SteamNest\steamnest-release.tar.gz` 且文件正常生成。

### Step 5：输出给用户的上线与验收命令
> **命令格式红线**：用户本机可能使用 **CMD** 或 **Windows PowerShell 5.1**，输出的命令必须满足**双兼容**：
> - 多条本地命令分多行书写，**不要**用 `&&` 拼接多条本地命令；
> - `ssh` 远程命令统一用**外层双引号 `"..."`**，内层仅使用单引号 `'...'`，不要出现 `%` 或嵌套双引号；
> - **不要**指引用户使用京东云 WebTerminal 上传文件或粘贴长命令（京东云 WebTerminal 无图形上传且易串字）。

**标准上线命令（如涉及数据库变更，先执行第四节备份）**：

```cmd
scp E:\projects2\SteamNest\steamnest-release.tar.gz root@117.72.29.107:/tmp/steamnest-release.new.tar.gz
ssh root@117.72.29.107 "if [ -f /tmp/steamnest-release.tar.gz ]; then mv -f /tmp/steamnest-release.tar.gz /tmp/steamnest-release.tar.gz.prev; fi && mv -f /tmp/steamnest-release.new.tar.gz /tmp/steamnest-release.tar.gz && rm -rf /srv/steamnest/release && mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh"
```

> `jdcloud-deploy.sh` 会自动完成：同步后端源码 / 前端静态文件 / 荣誉图标 / Compose 与代理配置 → 修正权限 → 构建并重启 `backend`（若 `nodes.yaml` 存在自动一并维护 `steamnest-proxy`）→ **自动重载 `steamnest-nginx` 刷新 upstream IP 缓存** → 检查 `/health`、容器资源水位与 `steamcommunity.com` 代理连通性。

**若本次上线同时修改了 `.env.jdcloud.local`**，在执行 `ssh` 部署前多传一行：
```cmd
scp E:\projects2\SteamNest\.env.jdcloud.local root@117.72.29.107:/srv/steamnest/secrets/.env
```

---

## 三、单项配置热更新（无需重新打包构建，5 秒生效）

### 1. 仅更新 `.env`
先更新本地 `E:\projects2\SteamNest\.env.jdcloud.local`（保证 LF 换行），再执行：
```cmd
scp E:\projects2\SteamNest\.env.jdcloud.local root@117.72.29.107:/srv/steamnest/secrets/.env
ssh root@117.72.29.107 "chmod 600 /srv/steamnest/secrets/.env && docker compose -f /srv/steamnest/docker-compose.test.yml -f /srv/steamnest/docker-compose.proxy.yml up -d --force-recreate backend && docker exec steamnest-nginx nginx -s reload && sleep 3 && curl -fsS http://127.0.0.1:8080/health && echo"
```

### 2. 仅更新 `ServiceAccount.json`（Cookie / 服务账号更新）
```cmd
scp E:\projects2\SteamNest\backend\config\ServiceAccount.json root@117.72.29.107:/srv/steamnest/secrets/ServiceAccount.json
ssh root@117.72.29.107 "chown 10001:10001 /srv/steamnest/secrets/ServiceAccount.json && chmod 600 /srv/steamnest/secrets/ServiceAccount.json && docker compose -f /srv/steamnest/docker-compose.test.yml -f /srv/steamnest/docker-compose.proxy.yml up -d --force-recreate backend && docker exec steamnest-nginx nginx -s reload && sleep 3 && curl -fsS http://127.0.0.1:8080/health && echo"
```

### 3. 仅更新代理节点订阅 `nodes.yaml`
把 `你的订阅链接` 替换为真实 Clash 订阅地址（保留单引号）：
```cmd
ssh root@117.72.29.107 "curl -fsSL -A 'clash.meta' '你的订阅链接' -o /srv/steamnest/secrets/proxy/nodes.yaml && chmod 600 /srv/steamnest/secrets/proxy/nodes.yaml && docker restart steamnest-proxy && sleep 5 && docker compose -f /srv/steamnest/docker-compose.test.yml exec -T backend python -c 'import app.steam_service as ss; print(len(ss.fetch_featured_games()))'"
```

### 4. 仅更新 Mihomo 代理分流规则 `mihomo-community-only.yaml`
```cmd
scp E:\projects2\SteamNest\deploy\mihomo-community-only.yaml root@117.72.29.107:/srv/steamnest/mihomo-community-only.yaml
ssh root@117.72.29.107 "docker restart steamnest-proxy && sleep 4 && docker logs --tail=20 steamnest-proxy"
```

---

## 四、数据库备份与回滚

### 上线前手动备份 SQLite 数据库
```cmd
ssh root@117.72.29.107 "cp /srv/steamnest/data/app.db /srv/steamnest/data/app.db.bak.$(date +%Y%m%d-%H%M%S) && ls -lh /srv/steamnest/data/app.db*"
```

### 回滚到上一个已上传版本
（前提：上线前已将旧包保留为 `/tmp/steamnest-release.tar.gz.prev`，或在上传新包前先执行一次备份）
```cmd
ssh root@117.72.29.107 "rm -rf /srv/steamnest/release && mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz.prev -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh"
```

---

## 五、线上排障速查（1 行命令）

### 1. 查看过滤 `/health` 后的真实业务日志
```cmd
ssh root@117.72.29.107 "docker ps -a; echo ===backend===; docker logs --tail=200 steamnest-backend 2>&1 | grep -v '/health' | tail -n 30; echo ===nginx===; docker logs --tail=100 steamnest-nginx 2>&1 | grep -v '/health' | tail -n 20; echo ===proxy===; docker logs --tail=20 steamnest-proxy 2>&1"
```

### 2. 验证商店推荐、钱包余额与代理连通性
```cmd
ssh root@117.72.29.107 "docker compose -f /srv/steamnest/docker-compose.test.yml exec -T backend python -c 'import app.steam_service as ss, app.service_accounts as sa; print(len(ss.fetch_featured_games()), sa.cached_wallet_balance(sa.resolve_account(None), refresh=True))'"
```

---

## 六、历史踩坑红线（切勿再踩）

1. **重建 `backend` 后必须重载 Nginx**：`steamnest-backend` 重建后 Docker 会分配新内网 IP，`steamnest-nginx` 若不执行 `docker exec steamnest-nginx nginx -s reload`，会一直连旧 IP 报 `502 Connection refused`。
2. **`ServiceAccount.json` 属主必须是 `10001:10001`**：`scp` 默认写成 `root:root`，容器内 UID `10001` 会因 `PermissionError` 读不到；且单文件挂载覆盖后必须 `--force-recreate backend`。
3. **不要直接上传本地 `.env`**：本地 `.env` 包含 `127.0.0.1:5173` 回调地址、Windows 路径及 CRLF 换行；线上统一维护并上传 `.env.jdcloud.local`。
4. **北京机房 Steam 分流策略**：`steamcommunity.com` 直连被拒、`store.steampowered.com` 间歇超时 20s+，因此 `STEAM_PROXY_HOSTS` 需包含 `steamcommunity.com,store.steampowered.com,login.steampowered.com`，与 `mihomo-community-only.yaml` 保持一致；`checkout.steampowered.com`、`api.steampowered.com`、支付宝、QQ 邮箱保持直连。
5. **CMD / PowerShell 5.1 命令兼容**：严禁给用户输出带外层单引号或用 `&&` 拼接多条本地命令的指令；上传用 `scp`，远程执行用 `ssh root@117.72.29.107 "..."`。
6. **保留可回滚旧包**：标准上线命令先上传到 `/tmp/steamnest-release.new.tar.gz`，再由服务器原子轮转旧包为 `.prev`，切勿直接覆盖 `/tmp/steamnest-release.tar.gz` 后再备份。
