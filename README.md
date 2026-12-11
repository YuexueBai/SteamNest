# SteamNest

SteamNest 后端：FastAPI + SQLAlchemy + SQLite/PostgreSQL，提供 Steam 账号绑定、好友请求、游戏赠送、社区奖励与支付宝收付款。仓库内的 `frontend/` 只保留管理后台静态页；用户端是独立仓库 `SteamNestFrontEnd`。

环境变量与默认值以 [`backend/app/core/config.py`](backend/app/core/config.py) 与 [`.env.example`](.env.example) 为准（`AVATAR_*`、worker 数等少量部署级变量由 Compose 或对应模块直接读取）；HTTP 契约以运行时 `/docs`（OpenAPI）为准。给 AI/协作者的约定见 [`AGENTS.md`](AGENTS.md)。

## 快速开始

### 本地直接运行（无 Redis / Kafka）

```bash
python -m venv .venv
.venv/Scripts/pip install -r backend/requirements.txt   # Linux/macOS: .venv/bin/pip
cp .env.example .env                                    # 按需填写
cd backend
uvicorn app.main:app --reload
```

启动时会自动读取仓库根目录 `.env`。不配置 `REDIS_URL` / `KAFKA_BOOTSTRAP_SERVERS` 时，缓存降级为进程内 L1 + SQLite L3；未配置 Kafka 时事件直接丢弃，业务流程自身的数据仍会写库，不能依赖事件做审计或回放。

本地用户端优先使用 Vite 代理（配置在 `SteamNestFrontEnd` 仓库），直连后端只是临时兜底；只有确实需要直连时才在 `.env` 配置 `CORS_ALLOWED_ORIGINS`。

- 管理后台：<http://127.0.0.1:8000/admin.html>（`/` 会 302 跳转）
- 健康检查：<http://127.0.0.1:8000/health>
- API 文档：<http://127.0.0.1:8000/docs>

### Docker Compose 完整栈

```bash
cp .env.example .env
docker compose up -d --build
docker compose ps
curl http://localhost:8080/health
```

| 服务 | 作用 |
| --- | --- |
| `nginx` | 唯一入口（默认 `:8080`），托管管理后台并反代 `/auth`、`/steam`、`/payments`、`/admin`、`/system`、`/docs` |
| `backend` | FastAPI + uvicorn，只在内网 `8000` |
| `worker` | Kafka 消费者，把事件汇总到 Redis |
| `redis` | 可选 L2 缓存；事件计数、去重、最近事件 |
| `kafka` | 单节点 KRaft 事件总线 `steamnest.events`，失败消息进 `.dlq` |

端口冲突时改 `.env` 的 `STEAMNEST_HTTP_PORT`。SQLite 在 `steamnest-data` 卷的 `/data/app.db`。

## 首次配置

1. **Steam**：填 `STEAM_API_KEY`；把 `backend/config_sample/ServiceAccount.json` 复制为 `backend/config/ServiceAccount.json`（已 gitignore），填入服务账号 Cookie。Cookie 等同登录态，只能放服务器文件，禁止提交或写日志。
2. **支付**：本地默认支付宝沙箱。正式环境必须设置 `ALIPAY_IS_SANDBOX=false`、正式网关、`ALIPAY_SELLER_ID`、公网 HTTPS 的 `ALIPAY_NOTIFY_URL` / `ALIPAY_RETURN_URL` / `ALIPAY_FRONTEND_URL`；位于 Nginx/SLB 后设 `TRUST_PROXY_HEADERS=true`。
3. **交货开关**：本地调试保持 `STEAM_GAME_DELIVERY_ENABLED=false`、`STEAM_AWARD_DELIVERY_ENABLED=false`（付款入账但跳过真实扣款/发货）；正式上线改为 `true`。沙箱支付 + 真实交付会在启动时被拒绝，除非显式设 `STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true`。
4. **管理员**：`cd backend && python -m app.cli.admin_cli create-admin <username>`（密码交互输入；仅本地可创建，无 HTTP 注册入口）。

## 数据库迁移（Alembic）

启动时 `database.upgrade_database_schema()` 会：

1. `Base.metadata.create_all()` 创建缺失的表；
2. 执行历史 SQLite 补列/索引（`ensure_schema_updates()`）；
3. 若库中没有 `alembic_version`，把现有库 `stamp` 到 `0001_baseline`；
4. 执行 `alembic upgrade head`。

因此新库、旧库和已引入 Alembic 的库都能直接启动；已有库不会被 baseline 重复建表。迁移脚本位于 `backend/migrations/`。

```bash
cd backend
python -m alembic current                 # 查看当前 revision
python -m alembic upgrade head            # 手动升级
python -m alembic revision --autogenerate -m "add xxx column"
python -m alembic -x db_url=sqlite:///tmp.db upgrade head   # 临时库验证
```

新增数据库变更的流程：

1. 修改 `backend/app/core/models.py`；
2. 运行 `alembic revision --autogenerate -m "..."`；
3. **人工检查生成的 revision**：SQLite 使用 batch 模式，确认部分索引、默认值、数据迁移语句正确；
4. 在临时库执行 `upgrade head` 与全量测试；
5. 提交 migration 文件。启动时会自动执行。

## 核心流程

### Steam 绑定与好友请求

- `GET /steam/binding/preview?steam_id=...`：只读预览，返回归一化 SteamID64、昵称、头像；不写库。
- `POST /steam/binding` / `DELETE /steam/binding`：绑定/解绑。每个站点账号最多绑定一个 Steam 账号，同一个 Steam 账号不可被多个站点账号绑定。
- `GET|POST|DELETE /steam/friend-requests`：以服务账号身份发起/查询/撤回好友请求。未处理请求 5 分钟后由后台自动撤回，避免占用好友位。

服务账号好友页与好友请求使用 Steam 社区内部 AJAX 接口（非官方 API），Cookie 采用按域名作用域的 `CookieJar`；扁平 `Cookie` 头会导致 `login.steampowered.com/jwt/refresh` 失效并陷入 302 循环。

### 游戏赠送

流程：`搜索/链接解析 → 选择具体购买项（版本/DLC/捆绑包）→ 服务账号报价 → 创建待支付订单并预扣钱包余额 → 支付宝支付 → 自动购买并直发礼物`。

- `GET /steam/games/pricing`、`/steam/games/featured`、`/steam/games`、`/steam/games/{app_id}`、`/steam/games/{app_id}/options`
- `POST /steam/games/resolve`：解析 `/app/`、`/sub/`、`/bundle/` 链接
- `POST /steam/games/quote`：按收礼人库核算权威价格；提前拦截 DLC 缺本体（`detail=24`）与已拥有（`detail=70`）
- `GET /steam/gift-providers`、`GET /steam/gift-eligibility`：服务账号、赠送资格与钱包余额
- `GET|POST /steam/orders`、`POST /steam/orders/{id}/gift|cancel`、`POST /steam/orders/payment-callback`

下单默认使用「缓存钱包余额 − 未释放预扣」；余额缺失/异常，或估算余量低于「订单所需 × `STEAM_ORDER_TIGHT_BALANCE_RATIO`（默认 1.2）」时，才同步回源防超卖。不要求已有礼物副本。余额未知返回 503 `balance_unavailable`，不足返回 409 `insufficient_balance`，币种不一致返回 409 `balance_currency_mismatch`。

自动购买使用现代 Steam 购物车直发礼物流：`DeleteCart → AddItemsToCart（绑定收礼人）→ inittransaction → getfinalprice → finalizetransaction → 账户账单核验`。资金安全约束：

- `finalizetransaction` **非幂等**；任何结果不明（超时、断连、非 1 响应）都必须先核对 Steam 账户账单，再决定 `purchased` 或 `unconfirmed`，绝不自动重试扣款。
- `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS` 默认 **1**；达到上限后只能人工核对并重置。
- 已有 `transid` / `purchase_reference` 的订单不会再次自动扣款。
- 订单失败保持 `paid` 与预扣，可通过 `python -m app.cli.game_cli` 处理：
  - `list-paid`、`retry <id>`
  - `clear-unconfirmed <id> --confirm-not-charged --reason ...`
  - `reset-purchase <id>`（仅 `failed` / `dry_run`）
  - `refund <id> [--offline] [--force] [--reason ...]`

Steam 侧已知限制（无法从代码推断，改动赠送链路前必读）：

- Complete the Set 捆绑包按收礼人库去重报价；若收礼人把「游戏详情」设为私密，Steam 可能无法扣除已拥有项，导致全价或校验失败。
- 服务账号与收礼人商店区域不一致时，可能触发跨区补差价或发行商区域限制，无法赠送。
- Must Purchase Together 捆绑包全有或全无：收礼人已拥有包内任意一项即无法赠送。
- `detail=24` = 收礼人缺少该 DLC 所需本体；`detail=70` = 已拥有该内容或捆绑包中的部分项。两者都应在下单前由 `/steam/games/quote` 拦截。

### 社区奖励

- `GET /steam/awards/catalog`：公开目录与定价
- `GET /steam/awards/offer`：个人化 offer，`providers[]` 含 `giftable_reactionids` / `gifted_reactionids`
- `GET|POST /steam/awards/orders`、`POST /steam/awards/orders/{id}/retry|cancel`

`giftable_reactionids = 剩余目录 − 本站该账号已赠送 − 点数买不起`；`gifted_reactionids` 来自本站 `delivered` / `partially_delivered` 订单中的 `sent` 条目。交付前后都用 `GetReactions` 对账，`AddReaction` 不可撤销，失败不会自动退款。

### 支付与退款

- PC 默认 `ALIPAY_PC_MODE=redirect`（新标签页打开支付宝收银台，原页轮询）；可选 `embed` 内嵌 `qr_pay_mode=4` 二维码。
- 移动端在 `ALIPAY_WAP_ENABLED=true` 时走手机网站支付。
- `GET /payments/config`、`POST /payments/alipay/checkout`、`POST /payments/alipay/orders/{order_type}/{order_id}/sync`
- `GET /payments/alipay/return`、`POST /payments/alipay/notify`
- `POST /admin/orders/{order_type}/{order_id}/refund`（管理员）、`GET /admin/payments/audit-logs`、`POST /admin/payments/reconcile-bill`

异步通知为主通道，同步回跳只作为触发信号并强制服务端 `alipay.trade.query` 复核。退款使用 `refunding` 中间态与条件 `UPDATE` 原子占位，`out_request_no` 按订单确定性生成；`fund_change=N` 时二次查询确认，失败写入 `refund_tasks` 指数退避重试。迟到支付按支付宝实际付款时间 + `ALIPAY_LATE_PAYMENT_GRACE_SECONDS` 判定。

领域事件（`user.*`、`steam.bound|unbound`、`friend_request.updated`、`game_order.*`、`award_order.*`、`payment.alert`、`feature.updated`）写入 Kafka；未配置 Kafka 时事件被丢弃，业务数据仍写库。

### 注册邮箱验证

- `GET /auth/config`、`POST /auth/register/email-code`、`POST /auth/register`
- `MAIL_MODE=disabled|console|smtp`；`console` 只把验证码打到日志，`smtp` 走真实发信。
- 验证码只存哈希；同一邮箱 60 秒冷却、600 秒有效、最多输错 5 次；发信使用两阶段短事务（先落 `sending`，SMTP 在事务外执行，成功后再置 `active`）；核销在单个短事务内条件消费验证码并建号，SMTP 永不进入 SQLite 写锁。
- 站点发信邮箱 `MAIL_DEFAULT_*` 与 Steam 服务账号绑定邮箱 `STEAM_SERVICE_MAIL_*` 严格隔离，后者不会回落到前者。

## 管理后台与功能开关

管理员与站点用户完全独立（`admin_users` / `admin_tokens`），只有 `create-admin` 可创建。

| key | 默认 | 控制范围 |
| --- | --- | --- |
| `game_shop` | `false` | 游戏搜索、推荐、可购项、报价与下单 |
| `community_rewards` | `false` | `/steam/awards/*` 目录、offer 与下单 |

开关经 30 秒缓存读取（L1 3 秒），`PATCH /admin/features/{key}` 会立即失效缓存并生效。关闭后只阻断新浏览/下单，存量订单仍可查看、支付、取消与重试。新增付费功能必须在 `FEATURE_DEFINITIONS` 登记并使用 `Depends(require_feature(...))`。

## 运维

```bash
docker compose logs -f backend worker nginx
docker compose exec backend python -m app.cli.admin_cli list-admins
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
docker compose exec redis redis-cli HGETALL steamnest:events:counts
```

- 可观测性：`GET /system/status`（Redis/Kafka 连通与事件计数）、`GET /system/metrics`（路由延迟）、`GET /admin/cache/status`、`POST /admin/cache/refresh`。
- 数据库备份、发布、回滚与线上排障：见 [`docs/jdcloud-release-runbook.md`](docs/jdcloud-release-runbook.md)。
- 首次京东云部署：见 [`docs/jdcloud-test-deployment.md`](docs/jdcloud-test-deployment.md)。

### 部署约束

- **SQLite 必须单进程**：启动时检测 `WEB_CONCURRENCY` / `UVICORN_WORKERS` 并拒绝多 worker；多实例需迁移 PostgreSQL 并改用行锁/分布式锁。
- 余额预扣、日限额、点数预占依赖 `BEGIN IMMEDIATE` 与条件 `UPDATE`，不要改回「先查后写」。
- 多进程部署时，服务账号好友缓存、购物车锁与维护任务都需要额外协调。

## 文档索引

| 文档 | 用途 |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | 仓库结构、命令、不可回退的不变量与文档卫生规则 |
| [`docs/jdcloud-release-runbook.md`](docs/jdcloud-release-runbook.md) | 线上发布、热更新、回滚、排障 |
| [`docs/jdcloud-test-deployment.md`](docs/jdcloud-test-deployment.md) | 首次部署与验收 |
| [`docs/incidents/2026-12-09-steam-wallet-false-rejection.md`](docs/incidents/2026-12-09-steam-wallet-false-rejection.md) | 钱包重复扣款事故复盘与资金安全约束 |
| [`design/alipay-page-wap-payment-lifecycle.md`](design/alipay-page-wap-payment-lifecycle.md) | 支付宝收付款架构、状态机与上线检查 |
| [`design/community-awards-giftable-set-implementation.md`](design/community-awards-giftable-set-implementation.md) | 社区奖励可赠送集合的语义 |
| [`design/email-verification-and-mailbox.md`](design/email-verification-and-mailbox.md) | 注册邮箱验证与发信基础设施 |
| [`design/production-cors-tightening.md`](design/production-cors-tightening.md) | 生产 CORS 同源收紧、白名单配置与上线验证 |
| [`docs/code-cleanup-rules.md`](docs/code-cleanup-rules.md) | 清理/重构的安全红线与证据规范 |
