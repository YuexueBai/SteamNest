# 生产环境 CORS 收紧方案（同源优先）

> 状态：已实施，已审查（2026-12-11）。
> 适用部署：用户端 SPA 与管理后台由同一 Nginx 托管，API 经 `/auth`、`/steam` 等路径反代，浏览器侧全部同源。
> 用户端代码在独立仓库 `SteamNestFrontEnd`；本仓库只保留管理后台静态页。
> 本文只调整浏览器跨域策略，不改鉴权、限流与 Nginx 反代。

## 0. 结论

1. 生产不再使用 `allow_origins=["*"]`，改为环境变量 `CORS_ALLOWED_ORIGINS` 驱动的精确白名单；线上留空，即“只允许同源、拒绝所有跨域”。
2. 本地开发统一走 Vite 代理，前端只请求 5173，从根上避免跨域；`.env.example` 不提供 localhost 白名单默认值。
3. 只接受精确 origin，不支持 `*`、正则和 `null`；启动时校验，非法配置直接拒绝启动。
4. 方法收敛为实际使用的 `GET/HEAD/POST/PUT/PATCH/DELETE`，请求头只放行 `Authorization` 与 `Content-Type`；保持 `allow_credentials=False`。
5. 未来用户端拆到独立域名时只改环境变量，不改代码；但 `/avatars`、`/awards-media` 的 `Cross-Origin-Resource-Policy: same-site` 也需要同步评估。

## 1. 现状

[`backend/app/main.py`](../backend/app/main.py) 当前对所有来源开放：

```python
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
```

而 [`deploy/nginx-allinone.conf`](../deploy/nginx-allinone.conf) 的实际拓扑是：用户端静态页在 `/srv/steamnest/web`，管理后台在 `/ops/`，API 反代到同一个 `backend:8000`，浏览器看到的都是同一个 `http://<IP>:8080`。也就是说，生产环境下 `*` 没有带来任何功能收益。

历史上需要 CORS 的场景只有两类：

- 本地用户端 Vite 跑在 `127.0.0.1:5173`，直接请求 `127.0.0.1:8000`；
- 管理后台以 `file://` 打开，或通过 `?api=` 指向另一个地址。

本方案的做法是把第一类改成 Vite 代理、第二类改成 `http://127.0.0.1:8000/admin.html`，让生产与本地都不再需要跨域。`file://` 的 origin 会序列化成 `null`，不能安全地加入白名单。

风险要说准确：站点 Token 存在 `localStorage`，按 origin 隔离，第三方页面拿不到，所以这不是“任意网站都能读用户数据”的直接越权漏洞。真正的问题是任意站点都能把 API 当作自己的后端调用；一旦出现 XSS、Token 泄露或用户手工粘贴 Token，攻击页面没有任何 CORS 阻力；将来若改用 Cookie 会话，`*` 会直接扩大 CSRF 面；审计时也无法回答“哪些前端被允许跨域调用”。

## 2. 目标与非目标

目标：

- 生产浏览器跨域调用默认全部拒绝，只放行显式配置的 origin。
- 本地开发不用改代码就能按需放行，且优先通过同源代理避免 CORS。
- 未来前端拆域名只改 `.env`，不改中间件代码。
- 策略可测试、可审计，配置错误时启动即失败，而不是带病运行。

非目标：

- 不把 CORS 当访问控制；鉴权和限流仍是唯一的安全边界。
- 不引入 CSRF Token 或 Cookie 会话；当前全部使用 `Authorization: Bearer`。
- 不改 Nginx 同源反代，也不在 Nginx 层添加 `Access-Control-Allow-Origin`。

## 3. 目标策略

| 场景 | 浏览器 origin | 策略 |
| --- | --- | --- |
| 生产同源 | `http://<IP>:8080` 页面调 `/auth/...` | 同源，不需要 CORS |
| 生产跨域 | 任意其他 origin | 拒绝 |
| 本地 Vite 代理 | 5173 页面调 5173 的 `/auth`，代理到 8000 | 同源，不需要 CORS |
| 本地直连（不推荐） | 5173 页面调 8000 | 仅当白名单包含 5173 |
| 管理后台 | `http://127.0.0.1:8000/admin.html` | 同源 |
| `file://` 管理后台 | `null` | 拒绝，改用 http 打开 |

## 4. 配置设计

### 4.1 环境变量

新增一个变量，默认空：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CORS_ALLOWED_ORIGINS` | 空 | 逗号分隔的精确 origin；为空表示不启用 CORS |

示例：

```dotenv
# 生产：留空（同源部署，不需要任何跨域）
CORS_ALLOWED_ORIGINS=

# 本地临时直连后端（优先用 Vite 代理，不建议长期启用）
# CORS_ALLOWED_ORIGINS=http://127.0.0.1:5173,http://localhost:5173

# 未来用户端独立域名
# CORS_ALLOWED_ORIGINS=https://app.example.com
```

`.env.example` 建议只保留注释行，避免生产直接复制后把 localhost 带上线；本地开发按需取消注释。

### 4.2 解析与校验

在 [`backend/app/core/config.py`](../backend/app/core/config.py) 中增加纯函数并在模块加载时求值：

```python
CORS_ALLOWED_ORIGINS = _parse_cors_origins(
    os.getenv("CORS_ALLOWED_ORIGINS", "")
)
```

解析规则：

- 按逗号拆分，去除首尾空白，丢弃空项。
- 必须是绝对 origin：`http`/`https` + 主机名，可选端口；不允许 path、query、fragment、userinfo。
- 拒绝 `*`（包括 `http://*`、`http://*.example.com`）、空白/控制字符和字面量 `null`。
- scheme 与 host 统一小写；去掉默认端口（`http:80`、`https:443`），避免浏览器发送的 `https://a.com` 与配置的 `https://a.com:443` 匹配不上。
- 非 ASCII 域名按 IDNA 归一化为 punycode，与浏览器实际发送的 Origin 对齐。
- 端口 0 视为非法。
- 去重并保持配置顺序。
- 任一项非法时抛出 `ValueError`，让进程启动失败。

不支持通配子域名和正则。需要多个子域时逐个列出，避免 `https://.*\.example\.com` 这类容易写错的规则。

不合法的 origin 一律让进程启动失败，但“非 loopback 却使用 `http`”不做拦截，只记录一次警告。原因是当前预发环境本身就是 `http://IP`，硬拦截会挡住合法的联调部署；生产同源不需要填白名单，默认仍是最严格状态。等预发迁到 HTTPS 后，可以再把警告升级为启动失败。

## 5. 中间件装配

[`backend/app/main.py`](../backend/app/main.py) 改成“白名单为空就不挂中间件”，并显式列出方法与请求头：

```python
CORS_ALLOW_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
CORS_ALLOW_HEADERS = ("Authorization", "Content-Type")


def configure_cors(target: FastAPI) -> None:
    if not CORS_ALLOWED_ORIGINS:
        return
    target.add_middleware(
        CORSMiddleware,
        allow_origins=list(CORS_ALLOWED_ORIGINS),
        allow_methods=list(CORS_ALLOW_METHODS),
        allow_headers=list(CORS_ALLOW_HEADERS),
        allow_credentials=False,
        max_age=600,
    )
```

几个约束：

- `configure_cors(app)` 放在 `MetricsMiddleware` 之后调用，保持 CORS 位于最外层，异常响应也能带上跨域头。
- 白名单为空时不添加中间件。同源请求本来就不需要 CORS；跨域预检会得到 405，且不会出现任何 `Access-Control-*` 响应头。相比“挂一个空 allow_origins 的中间件”，这样行为更明确，也避免 Starlette 返回自己的 400 文本。
- `Authorization` 不是 CORS 安全列表请求头，跨域带 Token 必然触发预检，所以必须显式放行；`Accept` 属于安全列表头，不用列。
- 当前没有文件下载接口，不需要 `expose_headers`。
- `allow_credentials=False` 是刻意保持的。Bearer Token 放在请求头里，不属于 CORS 的 credentials；将来若改 Cookie，必须同时改这里并逐项复核来源。
- 白名单里出现非 loopback 的 `http://` origin 时，用 `logger.warning` 记录一次“明文跨域来源”，但继续启动。当前预发环境是 `http://IP`，硬失败会挡住联调；警告保留可见性，等迁 HTTPS 后再升级为启动校验。

## 6. 开发与部署

### 6.1 本地开发：Vite 代理（已确认）

在 `SteamNestFrontEnd` 的 `vite.config.ts`（或 `.js`）里增加代理。目标是让浏览器始终只看到 `127.0.0.1:5173`，后端请求由 Vite 转发到 `127.0.0.1:8000`，这样本地也不需要开放任何 CORS。

```ts
import { defineConfig } from "vite";

const backend = "http://127.0.0.1:8000";
const proxy = (target: string) => ({ target, changeOrigin: true });

export default defineConfig({
  server: {
    proxy: {
      "/auth": proxy(backend),
      "/steam": proxy(backend),
      "/payments": proxy(backend),
      "/features": proxy(backend),
      "/system": proxy(backend),
      "/avatars": proxy(backend),
    },
  },
});
```

说明：

- 不要代理 `/`，否则 SPA 页面、静态资源和 HMR 都会被转发到后端。
- `/avatars` 必须代理：后端在开发模式下直接挂载该路径，接口返回的又是相对地址 `/avatars/...`。
- `/awards-media` 由 Nginx 托管，FastAPI 并不提供；本地要测荣誉图标，把 `.awards-media` 复制到前端 `public/`，不要写进 proxy。
- `/admin` 不放进用户端代理。管理后台是独立静态页，本地直接开 `http://127.0.0.1:8000/admin.html`；只有用户端确实调用 `/admin/*` 时才补。
- `/health` 可选，只用于本地排查。
- 支付宝同步回跳地址 `http://127.0.0.1:5173/payments/alipay/return` 会先到 Vite，再由 `/payments` 代理到后端；后端验签后按 `ALIPAY_FRONTEND_URL` 重定向回 SPA，这条链路和代理设计一致。

**路由冲突检查**：Vite 的 proxy 是前缀匹配。如果用户端路由里存在以 `/auth`、`/steam`、`/payments`、`/features`、`/system` 开头的页面路径，刷新页面时会被当成 API 转发，拿到 JSON 而不是 SPA。实施前对照前端路由表；有冲突就改页面路径，或另开一个专用 API 前缀，不要用 `bypass` 之类的临时代码掩盖。

代理生效后，本地 `.env` 保持 `CORS_ALLOWED_ORIGINS` 为空。验证方式：打开 DevTools 的 Network，API 请求的地址应该是 `127.0.0.1:5173/...`，不是 `127.0.0.1:8000/...`。

管理后台不要再用 `file://` 打开，也不要把 `null` 加进白名单。

### 6.2 生产部署

- `.env` 保持 `CORS_ALLOWED_ORIGINS=` 为空。Docker Compose 通过 `env_file` 传入，改完只需重建 backend 容器，Nginx 不用动。
- 确认 Nginx 配置中没有 `add_header Access-Control-Allow-Origin`；当前两份配置都没有，不要新增，避免与后端响应头重复。
- 支付宝 `notify` 是服务端到服务端调用，`return` 是顶层页面跳转，都不受浏览器 CORS 限制，本次调整不影响支付链路。
- 将来用户端拆到独立域名时，填入精确的 `https://...` 并重启 backend 即可。同时检查：
  - `/avatars/`、`/awards-media/` 的 `Cross-Origin-Resource-Policy: same-site` 会阻止跨站嵌入图片，需要改成合适的策略，或让前端域名反代这些静态资源；
  - 若前端需要读取图片像素（Canvas），还需要允许资源跨域。

## 7. 实施清单

| 文件 | 改动 |
| --- | --- |
| `backend/app/core/config.py` | 新增解析函数与 `CORS_ALLOWED_ORIGINS`，非法值启动失败 |
| `backend/app/main.py` | 用 `configure_cors(app)` 替换 `allow_origins=["*"]` |
| `.env.example` | 增加注释示例与“生产留空”的说明 |
| `SteamNestFrontEnd/vite.config.*` | 增加第 6.1 节的 dev proxy（不在本仓库） |
| `README.md` | 快速开始补一句：本地优先 Vite 代理，直连只是临时兜底 |
| `docs/jdcloud-release-runbook.md` | 生产 `.env` 检查项加入 `CORS_ALLOWED_ORIGINS=` |
| `AGENTS.md` | 增加一行不变量：生产 CORS 默认同源，扩展来源必须走环境变量 |
| `backend/tests/test_cors_policy.py` | 新增解析与预检行为测试 |

测试建议：

- 纯函数：空值、空白、重复项、默认端口归一化、尾部斜杠、`*`、`null`、带 path、带 userinfo 的拒绝。
- 仓库没有 `httpx` / `TestClient` 依赖，不要为测试新增依赖。用新的 `FastAPI` 实例调用 `configure_cors`，再用直接调用 ASGI（`asyncio` + `scope/receive/send`）的小型 harness 验证：
  - 白名单内 origin 的预检返回 200，且带 `access-control-allow-origin`；
  - 白名单外 origin 的预检返回 400，且没有该响应头；
  - 白名单外 origin 的普通请求不返回该响应头；
  - 白名单为空时不挂中间件，预检返回 405。
- `test_docs_contract` 会自动检查 `.env.example` 中的新变量是否存在于 `config.py`，实现时保持这一点。

## 8. 灰度与回滚

1. 预发/测试环境先以空白名单部署，验证同源主流程：登录、Steam 绑定、沙箱下单、管理后台登录。
2. 用浏览器 DevTools 从另一个 origin 发起预检，确认被拒且无 `access-control-allow-origin`。
3. 生产只重建 backend 容器，随后执行 `/health` 检查和同源页面回归。
4. 回滚时把 `CORS_ALLOWED_ORIGINS` 改回需要的具体 origin 并重启 backend，不需要回滚代码或数据库；不要把 `*` 当作回滚手段。
5. 预检结果会被浏览器缓存 `max_age=600` 秒。切换后个别已打开的页面可能短时间内仍沿用旧结果，强制刷新即可；SQLite 单进程部署下重启有短暂停机，安排在低峰期。

## 9. 验收命令

```bash
# 允许来源：期望 200，并返回 access-control-allow-origin
curl -i -X OPTIONS http://127.0.0.1:8000/auth/login \
  -H 'Origin: http://127.0.0.1:5173' \
  -H 'Access-Control-Request-Method: POST' \
  -H 'Access-Control-Request-Headers: authorization,content-type'

# 未授权来源：期望 400，且没有 access-control-allow-origin
curl -i -X OPTIONS http://127.0.0.1:8000/auth/login \
  -H 'Origin: https://evil.example' \
  -H 'Access-Control-Request-Method: POST'

# 简单请求：服务器仍返回 200，但没有跨域头，浏览器会拦截读取
curl -i http://127.0.0.1:8000/health \
  -H 'Origin: https://evil.example'
```

生产环境白名单为空时，第一条预检应返回 405，第二、三条不返回任何 `Access-Control-*` 头；同源页面功能应完全正常。

## 10. 风险与边界

- CORS 只是浏览器策略，不能替代鉴权、限流和输入校验。服务端到服务端调用、原生 App、curl 都不受它约束。
- 当前预发是 `http://IP`。本方案对白名单中的非 loopback `http://` 只告警不拦截；这意味着如果预发将来真的配置跨域来源，链路上仍是明文。更稳妥的做法是先给预发补 HTTPS，再开放跨域。
- 前端以后新增非安全列表请求头时，必须同步加入 `CORS_ALLOW_HEADERS`，否则浏览器预检会失败，而服务端日志未必给出明显原因。
- `localhost` 与 `127.0.0.1` 是两个不同 origin，端口也参与匹配；需要哪个就配哪个。
- 移动端 WebView 或小程序若以 `file://`、自定义 scheme 运行，会发送 `Origin: null`，本方案会拒绝。上线前确认用户端确实跑在 http(s) 域名下。
- 不支持通配子域名。域名多时逐个维护，配置变更走发布流程。

## 11. 已确认的默认决策（2026-12-11）

1. 本地开发统一用 Vite 代理，按第 6.1 节配置；`.env.example` 不提供 localhost 默认白名单。
2. 近期不拆独立前端域名。生产 `CORS_ALLOWED_ORIGINS` 留空，只允许同源；将来拆域名时再加精确的 `https://` origin。
3. 当前没有 HTTPS，预发就是 `http://IP`。白名单中的非 loopback `http://` origin 只告警、不拒绝启动；生产同源不受影响。预发迁到 HTTPS 后，再把告警升级为启动失败。

实施时唯一需要现场确认的是第 6.1 节的“路由冲突检查”：对照 `SteamNestFrontEnd` 的路由表，确认没有页面路径落在代理前缀下。
