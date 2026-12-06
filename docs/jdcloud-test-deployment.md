# SteamNest 京东云 2C2G 线上测试版部署手册（免 SSH 密钥 · 控制台操作版）

本手册面向 **京东云北京 2C2G / 无域名无备案 / Docker 部署** 场景，采用 **Nginx + FastAPI（单进程 + 进程内 L1 内存缓存 + SQLite）** 极简同源架构，不启 Redis / Kafka / Worker，常驻内存低于 350 MB。

全程通过 **京东云网页控制台（WebTerminal 或 云助手）** 完成，无需配置本地 SSH 密钥。

---

## 零、私有仓库最快一键部署流程（推荐，全程只需 2 步）

由于前后端仓库均为 **私有仓库**，且京东云 WebTerminal 粘贴多行脚本容易吞字，项目已在 [deploy/](../deploy/) 下准备好全套脚本与配置：

- [pack-release.ps1](../deploy/pack-release.ps1)：本机一键打包后端源码 + 前端构建产物 `dist/` + 社区荣誉图标（**自动剔除 `.env`、`ServiceAccount.json`、`app.db` 等敏感/本地文件**）
- [jdcloud-init.sh](../deploy/jdcloud-init.sh)：服务器一次性初始化（2G Swap、Docker + Compose、国内镜像加速、`/srv/steamnest` 与 UID `10001` 权限、自动生成管理后台 BasicAuth 密码）
- [jdcloud-deploy.sh](../deploy/jdcloud-deploy.sh)：服务器一键同步代码/静态文件 + 重建启动容器 + `/health` 健康检查
- [docker-compose.test.yml](../deploy/docker-compose.test.yml)、[nginx-allinone.conf](../deploy/nginx-allinone.conf)、[.env.test.example](../deploy/.env.test.example)

> **前置状态**：`lavm-i0h4jp6su4`（公网 IP `117.72.29.107`）的 **`TCP 8080` 防火墙已放行**（规则 `fw-ptnq53dx5g`）。

### 执行只需 2 步（免 SSH 密钥、免配 GitHub Token）

1. **在本地 Windows PowerShell 打包**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1
   ```
   生成单文件 `E:\projects2\SteamNest\steamnest-release.tar.gz`（约 0.5–2 MB）。

2. **通过京东云 WebTerminal 上传并执行一行命令**：
   - 打开 https://lavm-console.jdcloud.com/ → `lavm-i0h4jp6su4` → **远程连接 → WebTerminal 登录**；
   - 点击 WebTerminal 的 **文件上传**，把 `steamnest-release.tar.gz` 上传到 `/tmp/`；
   - 执行这一行命令（首次会自动完成 Swap + Docker 初始化并打印管理台 BasicAuth 密码）：
     ```bash
     mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh
     ```
   - 随后按需把你的真实配置写入 `/srv/steamnest/secrets/.env` 与 `/srv/steamnest/secrets/ServiceAccount.json`，再重启后端生效：
     ```bash
     docker compose -f /srv/steamnest/docker-compose.test.yml up -d --force-recreate backend
     ```

---

## 一、京东云控制台操作入口（直达链接）

先确认你的实例是 **轻量云主机（LAVM）** 还是 **标准云主机（CVM）**，直接点击对应控制台链接：

| 用途 | 控制台链接 | 页面操作路径 |
| :--- | :--- | :--- |
| 京东云控制台总入口 | https://console.jdcloud.com/ | 登录后从左侧菜单进入对应计算产品 |
| **轻量云主机（LAVM）控制台** | https://lavm-console.jdcloud.com/ | 实例列表 → 操作列 **「远程连接」→「WebTerminal 登录」**；防火墙在 **实例详情 →「防火墙」** |
| **标准云主机（CVM）控制台** | https://cvm-console.jdcloud.com/（或 https://vm-console.jdcloud.com/） | 实例列表 → 操作列 **「远程连接」→「WebTerminal 登录」**；安全组在 **实例详情 →「安全组」** |
| 官方文档检索 | https://docs.jdcloud.com/ | 站内可搜「WebTerminal」「云助手」「轻量云主机防火墙」 |

### 两种免 SSH 密钥的网页命令执行方式

1. **方式 A：WebTerminal（网页终端，最推荐）**
   - 位置：目标实例 → **「远程连接」→「WebTerminal 登录」**。
   - 认证：直接使用实例 `root` 密码登录（忘记密码可在控制台实例操作列直接 **「重置密码」** 后重启生效）。
   - 优点：交互式终端、支持直接复制粘贴多行命令，且自带**网页端可视化文件上传/下载**（后面传前端 `dist` 包与 `ServiceAccount.json` 非常方便）。

2. **方式 B：云助手（Cloud Assistant，免登录、免密码直接下发脚本）**
   - 位置：控制台进入 **云主机 / 轻量云主机** → 左侧菜单 **「云助手」** → **「创建命令 / 执行命令」**。
   - 参数：命令类型选 **`shell`**、执行用户填 **`root`**、勾选目标实例，粘贴脚本提交即可，在「执行结果」里看标准输出和退出码。
   - 优点：连密码都不用输，适合运行一次性初始化脚本、拉代码、重启服务、查健康状态。

---

## 二、放行公网测试端口（8080）

无备案大陆服务器建议避开 80 / 443，统一用 **`http://<京东云公网IP>:8080`**（支付宝沙箱同步回跳与异步通知均支持 IP + 端口）。

- **轻量云主机**：进入实例详情 → **「防火墙」** → **「添加规则」**
  - 协议：`TCP`，端口：`8080`，源 IP：`0.0.0.0/0`，策略：`允许`
- **标准云主机 CVM**：进入实例详情 → **「安全组」** → **「入站规则」→「添加规则」**
  - 协议：`TCP`，端口范围：`8080`，源 IP：`0.0.0.0/0`，策略：`允许`

---

## 三、北京机房 Steam 连通性实测结果与精准分流方案

已在京东云北京轻量云主机（`lavm-i0h4jp6su4`）实测全部 6 个出站域名：

| 域名 | 用途 | 北京直连结果 | 路由策略 |
| :--- | :--- | :--- | :--- |
| `api.steampowered.com` | 账号预览、好友 API、社区奖励 API | **HTTP/2 200（直连秒通）** | 北京直连 |
| `store.steampowered.com` | 商店推荐/搜索/报价、钱包余额、点数页 | **HTTP/1.1 200（直连秒通）** | 北京直连 |
| `login.steampowered.com` | `jwt/refresh` 会话刷新 | **HTTP/1.1 302（直连秒通）** | 北京直连 |
| `checkout.steampowered.com` | 钱包自动结账与发礼 | **HTTP/2 302（直连秒通）** | 北京直连 |
| `avatars.steamstatic.com` | 头像本地化拉取 | **HTTP/2 200（直连秒通）** | 北京直连 |
| `steamcommunity.com` | 服务账号好友列表抓取、加/撤好友、社区 session | **超时（被阻断）** | **仅此域名走 `STEAM_HTTP_PROXY`** |

后端 [http_client.py](../backend/app/framework/http_client.py) 已内置**按域名精准分流代理**：
- 配置 `STEAM_HTTP_PROXY=http://<代理地址>:<端口>`（留空则全部直连）与 `STEAM_PROXY_HOSTS=steamcommunity.com`（默认值）；
- **只有 `steamcommunity.com` 走代理隧道**，商店/结账/API/头像/支付宝沙箱/QQ 邮箱全部保持北京直连，既无跨区钱包锁区风险，也不会干扰支付宝回调。

如需复测连通性，可执行：

```bash
curl -I --max-time 8 https://api.steampowered.com/ISteamWebAPIUtil/GetServerInfo/v1/
curl -I --max-time 8 https://store.steampowered.com/api/featuredcategories
curl -I --max-time 8 https://login.steampowered.com/
curl -I --max-time 8 https://checkout.steampowered.com/
curl -I --max-time 8 https://steamcommunity.com/
```

*(若在宿主机起了仅监听内网/本机的 HTTP 代理，例如端口 `7890`，可用 `curl -x http://127.0.0.1:7890 -I --max-time 8 https://steamcommunity.com/` 验证代理连通性。)*

---

## 四、服务器一次性环境初始化

将以下整段脚本粘贴到 **WebTerminal**（或通过 **云助手** 以 `root` 执行），一次性完成：
1. 创建 2 GB Swap（防止 2C2G 构建 Docker 镜像时内存不足）；
2. 安装 Docker Engine 与 Docker Compose 插件（兼容 Ubuntu / Debian / CentOS / AlmaLinux）；
3. 配置常用国内 Docker 镜像加速；
4. 初始化 `/srv/steamnest` 目录结构及 **UID `10001`** 权限（匹配 `backend/Dockerfile` 非 root 用户）。

```bash
set -euo pipefail

# 1. 创建 2G Swap（已有则跳过）
if ! swapon --show | grep -q '/swapfile'; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
free -h

# 2. 安装 Docker + Compose 插件 + git
if ! command -v docker >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update
    apt-get install -y ca-certificates curl gnupg git
    curl -fsSL https://mirrors.aliyun.com/docker-ce/linux/ubuntu/gpg | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg 2>/dev/null || true
    # 通用官方安装脚本（走阿里云镜像源）
    curl -fsSL https://get.docker.com | sh -s -- --mirror Aliyun
  else
    yum install -y yum-utils git curl
    curl -fsSL https://get.docker.com | sh -s -- --mirror Aliyun
  fi
  systemctl enable --now docker
fi

docker --version
docker compose version

# 3. 配置 Docker 国内镜像加速（如已有自定义配置请按需合并）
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

# 4. 创建持久化与部署目录（backend 容器运行用户为 UID/GID 10001）
mkdir -p /srv/steamnest/{repo,web,admin-web,data,avatars/users,avatars/providers,awards-media,secrets}
chown -R 10001:10001 /srv/steamnest/data /srv/steamnest/avatars
chmod 755 /srv/steamnest /srv/steamnest/web /srv/steamnest/admin-web /srv/steamnest/avatars /srv/steamnest/awards-media
chmod 700 /srv/steamnest/secrets

echo "=== 初始化完成 ==="
```

### 创建管理后台 Nginx Basic Auth 密码

为了避免管理后台 `/ops/admin.html` 和 `/docs` 直接裸奔在公网，用临时容器生成一份 `htpasswd`（把 `opsadmin` 和 `请改成强密码` 替换成你自己的）：

```bash
docker run --rm httpd:2.4-alpine htpasswd -nbB opsadmin '请改成强密码' > /srv/steamnest/secrets/admin.htpasswd
chmod 644 /srv/steamnest/secrets/admin.htpasswd
```

---

## 五、拉取后端代码与生成轻量部署配置

### 1. 获取 `SteamNest` 后端代码

> **提醒**：如果你本地 `SteamNest` 仓库有尚未推送的最新改动（如支付宝支付、游戏多选项报价等），请先在本机 `git commit && git push` 到 GitHub，再在服务器上拉取；若仓库是私有的，克隆地址可使用 GitHub Personal Access Token：`https://<TOKEN>@github.com/YuexueBai/SteamNest.git`。

```bash
if [ -d /srv/steamnest/repo/.git ]; then
  git -C /srv/steamnest/repo pull --ff-only
else
  git clone https://github.com/YuexueBai/SteamNest.git /srv/steamnest/repo
fi

# 同步管理后台静态文件到独立目录（与用户端完全隔离）
cp -a /srv/steamnest/repo/frontend/. /srv/steamnest/admin-web/
```

*(如果北京机房访问 GitHub 慢，也可直接在本机打包 `SteamNest` 为 zip/tar.gz，通过 WebTerminal 文件上传到 `/srv/steamnest/repo` 解压。)*

### 2. 写入轻量测试版 `docker-compose.test.yml`

仅包含 `backend` 与 `nginx`，显式置空 `REDIS_URL` 和 `KAFKA_BOOTSTRAP_SERVERS` 以启用进程内 L1 内存缓存：

```bash
cat << 'EOF' > /srv/steamnest/docker-compose.test.yml
name: steamnest-test

x-logging: &default-logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"

services:
  backend:
    build:
      context: /srv/steamnest/repo
      dockerfile: backend/Dockerfile
    image: steamnest-backend:test
    container_name: steamnest-backend
    env_file:
      - /srv/steamnest/secrets/.env
    environment:
      # 显式留空：关闭 Redis / Kafka，自动使用进程内 L1 内存缓存
      DATABASE_URL: sqlite:////data/app.db
      REDIS_URL: ""
      KAFKA_BOOTSTRAP_SERVERS: ""
      AVATAR_STORAGE_DIR: /data/avatars
      AVATAR_PUBLIC_BASE: /avatars
      TRUST_PROXY_HEADERS: "true"
      STEAM_AWARD_ACCOUNT_CONFIG: /run/secrets/ServiceAccount.json
    volumes:
      - /srv/steamnest/data:/data
      - /srv/steamnest/avatars:/data/avatars
      - /srv/steamnest/secrets/ServiceAccount.json:/run/secrets/ServiceAccount.json:ro
    # 方便容器内通过 http://host.docker.internal:<端口> 访问宿主机内网代理（如仅监听宿主机网桥）
    extra_hosts:
      - "host.docker.internal:host-gateway"
    healthcheck:
      test:
        [
          "CMD",
          "python",
          "-c",
          "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).read()",
        ]
      interval: 15s
      timeout: 5s
      retries: 10
      start_period: 15s
    restart: unless-stopped
    logging: *default-logging

  nginx:
    image: nginx:1.27-alpine
    container_name: steamnest-nginx
    ports:
      - "${STEAMNEST_HTTP_PORT:-8080}:80"
    volumes:
      - /srv/steamnest/nginx-allinone.conf:/etc/nginx/conf.d/default.conf:ro
      - /srv/steamnest/web:/srv/steamnest/web:ro
      - /srv/steamnest/admin-web:/srv/steamnest/admin-web:ro
      - /srv/steamnest/avatars:/srv/steamnest/avatars:ro
      - /srv/steamnest/awards-media:/srv/steamnest/awards-media:ro
      - /srv/steamnest/secrets/admin.htpasswd:/etc/nginx/admin.htpasswd:ro
    depends_on:
      backend:
        condition: service_healthy
    healthcheck:
      test: ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1/health || exit 1"]
      interval: 15s
      timeout: 5s
      retries: 6
      start_period: 5s
    restart: unless-stopped
    logging: *default-logging
EOF
```

### 3. 写入合并版 Nginx 配置 `/srv/steamnest/nginx-allinone.conf`

该配置把 **用户端 SPA（`/`）+ 管理后台（`/ops/admin.html`）+ 荣誉图标（`/awards-media/`）+ 头像缓存（`/avatars/`）+ FastAPI 接口** 全部整合到同一入口：

```bash
cat << 'EOF' > /srv/steamnest/nginx-allinone.conf
# 荣誉图标缓存策略：带 ?v=icon_version 强缓存，否则 7 天
map $arg_v $awards_media_icon_cache {
    default "public, max-age=2592000, immutable";
    ""      "public, max-age=604800";
}

upstream steamnest_backend {
    server backend:8000;
    keepalive 32;
}

server {
    listen 80;
    server_name _;

    root /srv/steamnest/web;
    index index.html;

    charset utf-8;
    client_max_body_size 4m;

    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_proxied any;
    gzip_types text/plain text/css text/xml application/json application/javascript application/xml image/svg+xml;

    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options SAMEORIGIN always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;

    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    proxy_connect_timeout 10s;
    proxy_send_timeout 120s;
    proxy_read_timeout 120s;

    # --- 后端业务 API ---
    location ~ ^/(auth|steam|payments|admin|system)(/|$) {
        proxy_pass http://steamnest_backend;
    }

    location = /health {
        proxy_pass http://steamnest_backend;
    }

    location = /features {
        proxy_pass http://steamnest_backend;
    }

    # --- API 文档（加 BasicAuth 保护） ---
    location ~ ^/(docs|openapi\.json|redoc)(/|$) {
        auth_basic "SteamNest Docs";
        auth_basic_user_file /etc/nginx/admin.htpasswd;
        proxy_pass http://steamnest_backend;
    }

    # --- 管理后台静态页（独立路径 /ops/ + BasicAuth，避免与用户端冲突） ---
    location = /ops {
        return 302 /ops/admin.html;
    }

    location ^~ /ops/ {
        auth_basic "SteamNest Admin";
        auth_basic_user_file /etc/nginx/admin.htpasswd;
        alias /srv/steamnest/admin-web/;
        index admin.html;
        add_header Cache-Control "no-cache";
    }

    # --- 本地头像缓存（后端写入，Nginx 只读直出） ---
    location = /avatars/manifest.json {
        alias /srv/steamnest/avatars/manifest.json;
        limit_except GET HEAD { deny all; }
        add_header Cache-Control "no-cache";
        add_header X-Content-Type-Options "nosniff";
        access_log off;
    }

    location ^~ /avatars/ {
        alias /srv/steamnest/avatars/;
        autoindex off;
        limit_except GET HEAD { deny all; }
        add_header Cache-Control "public, max-age=2592000, immutable";
        add_header X-Content-Type-Options "nosniff";
        add_header Cross-Origin-Resource-Policy "same-site";
        access_log off;
    }

    # --- 社区荣誉媒体图标 ---
    location = /awards-media/current.json {
        alias /srv/steamnest/awards-media/current.json;
        limit_except GET HEAD { deny all; }
        add_header Cache-Control "no-cache";
        add_header X-Content-Type-Options "nosniff";
        access_log off;
    }

    location ^~ /awards-media/ {
        alias /srv/steamnest/awards-media/current/;
        autoindex off;
        limit_except GET HEAD { deny all; }
        add_header Cache-Control $awards_media_icon_cache;
        add_header X-Content-Type-Options "nosniff";
        add_header Cross-Origin-Resource-Policy "same-site";
        access_log off;
    }

    # --- 用户端前端（Vite 哈希资源长缓存，index.html 不缓存） ---
    location ^~ /assets/ {
        try_files $uri =404;
        add_header Cache-Control "public, max-age=2592000, immutable";
        access_log off;
    }

    location = /index.html {
        add_header Cache-Control "no-cache";
    }

    location / {
        try_files $uri $uri/ /index.html;
    }
}
EOF
```

### 4. 创建机密配置文件 `.env` 与 `ServiceAccount.json`

先把下面模板里的 `<...>` 替换成你的真实测试配置（把 `<公网IP>` 换成京东云公网 IP），在 WebTerminal 中写入：

```bash
cat << 'EOF' > /srv/steamnest/secrets/.env
# --- Steam ---
STEAM_API_KEY=<你的 Steam Web API Key>
STEAM_AWARD_PROVIDER_STEAM_IDS=<启用的服务账号 17 位 SteamID，留空则全启用>
STEAM_STORE_COUNTRY=CN
STEAM_STORE_LANGUAGE=schinese
# 仅针对 steamcommunity.com 走可选 HTTP 代理（支持 http://host:port 或 http://user:pass@host:port）；
# 宿主机代理需监听 docker0 网桥或 0.0.0.0（但防火墙不要对外放行该端口），容器内用 host.docker.internal 访问；
# 留空表示全部直连（商店/结账/API/头像/支付宝均已实测北京直连可用）。
STEAM_HTTP_PROXY=
STEAM_PROXY_HOSTS=steamcommunity.com

# --- 支付宝沙箱（注意替换为你的京东云公网 IP） ---
STEAM_PAYMENT_MODE=alipay
ALIPAY_IS_SANDBOX=true
ALIPAY_GATEWAY_URL=https://openapi-sandbox.dl.alipaydev.com/gateway.do
ALIPAY_APP_ID=<沙箱 AppID>
ALIPAY_SELLER_ID=<沙箱 SellerID>
ALIPAY_APP_PRIVATE_KEY=<应用私钥单行字符串>
ALIPAY_PUBLIC_KEY=<支付宝公钥单行字符串>
ALIPAY_SIGN_TYPE=RSA2
ALIPAY_NOTIFY_URL=http://<公网IP>:8080/payments/alipay/notify
ALIPAY_RETURN_URL=http://<公网IP>:8080/payments/alipay/return
ALIPAY_FRONTEND_URL=http://<公网IP>:8080
ALIPAY_TIMEOUT_SECONDS=15

# --- 线上测试安全阀（首轮验证支付前务必保持 false，防误扣款/误发礼） ---
STEAM_GAME_DELIVERY_ENABLED=false
STEAM_AWARD_DELIVERY_ENABLED=false
STEAM_GAME_AUTO_PURCHASE=true
STEAM_GAME_AUTO_PURCHASE_DRY_RUN=true
STEAM_GAME_DISCOUNT_RATE=0.81
STEAM_GIFT_MIN_FRIEND_DAYS=30
STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE=false

# --- 管理定价接口密钥（强随机字符串） ---
STEAM_ADMIN_TOKEN=<生成一段32位以上随机字符>

# --- 注册邮箱验证 ---
AUTH_EMAIL_VERIFICATION_REQUIRED=true
# 测试期二选一：
#   console = 不发真邮件，直接 docker logs 看 6 位验证码（最省事）
#   smtp    = 走 QQ 邮箱真实发信（需填下面地址和授权码）
MAIL_MODE=console
MAIL_DEFAULT_ADDRESS=
MAIL_DEFAULT_AUTH_CODE=
MAIL_DEFAULT_FROM_NAME=SteamNest
MAIL_DEFAULT_SMTP_HOST=smtp.qq.com
MAIL_DEFAULT_SMTP_PORT=465
MAIL_DEFAULT_SMTP_SECURITY=ssl
EOF

chmod 600 /srv/steamnest/secrets/.env
```

写入 `ServiceAccount.json`（若首轮暂不测服务账号，可先放空对象 `{}` 让容器挂载不报错；后续随时通过 **WebTerminal 文件管理** 覆盖上传）：

```bash
# 占位示例；有真实配置时直接用 WebTerminal 文件上传覆盖此文件
echo '{}' > /srv/steamnest/secrets/ServiceAccount.json
chown 10001:10001 /srv/steamnest/secrets/ServiceAccount.json
chmod 600 /srv/steamnest/secrets/ServiceAccount.json
```

---

## 六、部署用户端前端与社区荣誉图标（免 SSH 密钥）

提供两种方式，**推荐方式 1**（2C2G 不跑 Vite 编译，且避免北京机房拉 Steam 图标失败）：

### 方式 1：本机构建 + WebTerminal 网页上传（推荐）

1. 在你本地 Windows PowerShell 执行：
   ```powershell
   cd E:\projects2\SteamNestFrontEnd
   npm run build
   tar -czf web-dist.tar.gz -C dist .
   # 若本地已有 .awards-media 目录，一并打包（可选）
   if (Test-Path .awards-media) { tar -czf awards-media.tar.gz -C .awards-media . }
   ```
2. 打开京东云 **WebTerminal** → 点击右上角/侧边栏 **文件上传**，把 `web-dist.tar.gz`（约 0.2 MB）和 `awards-media.tar.gz` 上传到 `/tmp/`。
3. 在 WebTerminal 解压到位：
   ```bash
   rm -rf /srv/steamnest/web/*
   tar -xzf /tmp/web-dist.tar.gz -C /srv/steamnest/web/
   rm -f /tmp/web-dist.tar.gz

   # 如上传了社区荣誉图标包：
   if [ -f /tmp/awards-media.tar.gz ]; then
     rm -rf /srv/steamnest/awards-media/*
     tar -xzf /tmp/awards-media.tar.gz -C /srv/steamnest/awards-media/
     rm -f /tmp/awards-media.tar.gz
   fi
   ```

### 方式 2：纯服务器命令（用临时 Node 容器构建，免上传文件）

前提：`SteamNestFrontEnd` 最新代码已推送到 GitHub，且第 4 步已开启 2G Swap。

```bash
mkdir -p /srv/steamnest/frontend-repo
if [ -d /srv/steamnest/frontend-repo/.git ]; then
  git -C /srv/steamnest/frontend-repo pull --ff-only
else
  git clone https://github.com/YuexueBai/SteamNestFrontEnd.git /srv/steamnest/frontend-repo
fi

docker run --rm \
  -v /srv/steamnest/frontend-repo:/src \
  -w /src \
  node:22-alpine sh -c "npm config set registry https://registry.npmmirror.com && npm ci && npm run build"

rm -rf /srv/steamnest/web/*
cp -a /srv/steamnest/frontend-repo/dist/. /srv/steamnest/web/
```

---

## 七、启动服务、初始化管理员与验收

### 1. 构建并启动容器

> **国内 PyPI 加速提示**：`backend/Dockerfile` 已原生支持 `PIP_INDEX_URL` 构建参数，且 `deploy/docker-compose.test.yml` 默认已配置清华源（`https://pypi.tuna.tsinghua.edu.cn/simple`），无需手工修改 Dockerfile；如需切换镜像源，在构建时传入 `--build-arg PIP_INDEX_URL=<镜像地址>` 即可。

启动服务：

```bash
cd /srv/steamnest
docker compose -f docker-compose.test.yml up -d --build
docker compose -f docker-compose.test.yml ps
```

看到 `steamnest-backend` 和 `steamnest-nginx` 均为 **`Up (healthy)`** 即启动成功。

### 2. 创建管理后台管理员账号

```bash
docker compose -f /srv/steamnest/docker-compose.test.yml exec backend \
  python -m app.admin_cli create-admin admin
```

按提示输入两次管理员密码即可。

### 3. 端到端验收清单

| 序 | 验收项 | 操作 / 检查方式 | 预期结果 |
| :--- | :--- | :--- | :--- |
| 1 | 后端健康检查 | 浏览器访问 `http://<公网IP>:8080/health` | 返回 `{"status":"ok"}` |
| 2 | 用户端首页 | 访问 `http://<公网IP>:8080/` | 页面正常渲染，浏览器控制台无 404 / Mixed Content |
| 3 | 管理后台保护与开关 | 访问 `http://<公网IP>:8080/ops/admin.html` | 先弹出 BasicAuth，登录后用 `admin` 登录，打开 `game_shop` / `community_rewards` 开关 |
| 4 | 注册与验证码 | 首页注册新账号 | `MAIL_MODE=console` 时在 `docker compose -f /srv/steamnest/docker-compose.test.yml logs --tail=50 backend` 中看到 6 位验证码 |
| 5 | Steam 绑定预览 | 账号中心输入 SteamID 预览并绑定 | 正常显示昵称与头像（若超时则说明需启用 Steam 代理） |
| 6 | 媒体与头像 | 打开社区荣誉页 | `/awards-media/...` 与 `/avatars/...` 返回 `200` 且带缓存头 |
| 7 | 支付宝沙箱支付与回调 | 创建测试订单 → 支付宝沙箱 App 扫码付款 | 查看日志出现 `POST /payments/alipay/notify` 返回 `200`，订单变为 `paid`（安全阀开启时跳过真实扣款） |
| 8 | 资源水位 | 执行 `docker stats --no-stream` | 两个容器总内存稳定在 200–350 MB 左右 |

---

## 八、日常运维与排障速查

```bash
# 查看实时日志
docker compose -f /srv/steamnest/docker-compose.test.yml logs -f --tail=100 backend nginx

# 仅更新后端代码并重建
git -C /srv/steamnest/repo pull --ff-only
cp -a /srv/steamnest/repo/frontend/. /srv/steamnest/admin-web/
docker compose -f /srv/steamnest/docker-compose.test.yml up -d --build backend

# 修改 .env 或 ServiceAccount.json 后重启后端生效
docker compose -f /srv/steamnest/docker-compose.test.yml up -d --force-recreate backend

# 修改 Nginx 配置后先校验再重载
docker compose -f /srv/steamnest/docker-compose.test.yml exec nginx nginx -t
docker compose -f /srv/steamnest/docker-compose.test.yml exec nginx nginx -s reload

# 备份 SQLite 数据库（带时间戳）
cp /srv/steamnest/data/app.db "/srv/steamnest/data/app.db.bak.$(date +%Y%m%d-%H%M%S)"
```

### 常见故障速查

1. **后端启动报 `PermissionError: /data/app.db` 或 `/data/avatars`**
   - 原因：宿主机挂载目录不是 UID `10001`。
   - 修复：`chown -R 10001:10001 /srv/steamnest/data /srv/steamnest/avatars` 后重启 `backend`。
2. **支付宝沙箱付款成功，但订单未变 `paid`**
   - 检查京东云防火墙/安全组是否已对 `0.0.0.0/0` 放行 `TCP 8080`；
   - 检查 `nginx` 日志里是否有来自支付宝的 `POST /payments/alipay/notify` 记录；
   - 检查 `.env` 里 `ALIPAY_NOTIFY_URL` 是否与实际公网 IP/端口一致、支付宝公钥是否为沙箱**支付宝公钥**（非应用公钥）。
3. **打开 `/ops/admin.html` 一直 404**
   - 确认已执行 `cp -a /srv/steamnest/repo/frontend/. /srv/steamnest/admin-web/`，且 `/srv/steamnest/admin-web/admin.html` 存在。
4. **Steam 接口普遍 502 / 504**
   - 重新跑第三节的 3 条 `curl` 确认北京机房直连情况；若 `steamcommunity.com` 被阻断，再为 `http_client.py` 启用 `STEAM_HTTP_PROXY` 专项代理。
