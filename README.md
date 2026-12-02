# SteamNest

## 管理后台

`frontend/` 只保留控制面板（`admin.html`、`admin.js`、`styles.css`、`tokens.css`），由后端同源托管；用户端已拆分到独立项目。
启动 FastAPI 后访问 <http://127.0.0.1:8000/admin.html> 登录管理后台。
使用 Docker Compose 部署时入口是 Nginx 的 <http://localhost:8080/admin.html>，详见下一节。

## 容器化部署（Nginx / Redis / Kafka）

仓库根目录提供 `docker-compose.yml`，一条命令启动完整栈：

| 服务 | 镜像/构建 | 作用 |
| --- | --- | --- |
| `nginx` | `nginx:1.27-alpine` | 托管 `frontend/` 静态页面，反向代理 `/auth`、`/steam`、`/admin`、`/system`、`/docs` 到后端；宿主机默认 `http://localhost:8080` |
| `backend` | `backend/Dockerfile` | FastAPI + uvicorn，仅内网 `8000`，不直接暴露 |
| `worker` | 复用 backend 镜像 | Kafka 消费者，把事件汇总到 Redis |
| `redis` | `redis:7.4-alpine` | Steam 外部接口短期缓存、Kafka 事件计数/去重/最近事件 |
| `kafka` | `apache/kafka:3.9.1`（KRaft 单节点） | 领域事件总线 `steamnest.events`，失败消息 `steamnest.events.dlq` |
| `kafka-init` | 复用 kafka 镜像 | 一次性创建 topic（3 分区 / DLQ 1 分区） |

### 启动

```bash
cp .env.example .env    # 按需填写 Steam 密钥；不填也能启动，只是对应功能不可用
docker compose up -d --build
docker compose ps
curl http://localhost:8080/health
```

访问入口：

- 管理后台：<http://localhost:8080/admin.html>（根路径 `/` 也跳转到这里）
- 基础设施状态：<http://localhost:8080/system/status>
- API 文档：<http://localhost:8080/docs>

端口被占用时在 `.env` 修改 `STEAMNEST_HTTP_PORT`（容器内仍是 80）。
SQLite 数据位于 `steamnest-data` 卷（容器内 `/data/app.db`）；Redis / Kafka 分别使用
`redis-data`、`kafka-data` 卷。

### 常用运维命令

```bash
docker compose logs -f backend worker nginx
docker compose exec backend python -m app.admin_cli create-admin admin
docker compose restart nginx
```

Kafka：

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic steamnest.events --from-beginning
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh \
  --bootstrap-server localhost:9092 --topic steamnest.events.dlq --from-beginning
```

Redis：

```bash
docker compose exec redis redis-cli HGETALL steamnest:events:counts
docker compose exec redis redis-cli LRANGE steamnest:events:recent 0 4
```

管理员事件查询（先登录拿 Token）：

```bash
curl -s -X POST http://localhost:8080/admin/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"你的密码"}'
curl -s "http://localhost:8080/admin/events?limit=20" \
  -H "Authorization: Bearer <access_token>"
```

### 清理

```bash
docker compose down            # 停止并删除容器/网络，保留数据卷
docker compose down -v         # 同时删除 SQLite / Redis / Kafka 数据卷
docker compose down --rmi local
```

### Redis 与 Kafka 的用途

- Redis：
  - 缓存 Steam 商店推荐、关键词搜索与游戏详情（默认 60 秒，`REDIS_CACHE_TTL_SECONDS`）；
    Redis 不可用时自动直连 Steam，接口行为不变。
  - worker 用 Redis 做事件去重（`steamnest:events:seen:*`）、事件计数
    （`steamnest:events:counts`）和最近事件列表（`steamnest:events:recent`）。
- Kafka：API 写库成功后发布领域事件；Kafka 不可用时只写库，不影响接口返回。
  - `user.registered` / `user.logged_in` / `user.logged_out`
  - `steam.bound` / `steam.unbound`
  - `friend_request.updated`
  - `steam_gift.sent` / `steam_gift.failed`
  - `game_order.created|paid|gifted|failed|cancelled`
  - `award_order.created|paid|delivered|partially_delivered|failed|cancelled`
  - `feature.updated`

  worker 消费后写入 Redis；无法解析或处理失败的消息转发到 DLQ。

事件信封：

```json
{"event_id":"...","event_type":"game_order.paid","version":1,
 "occurred_at":"2026-11-21T08:00:00+00:00","source":"steamnest-api","payload":{...}}
```

### 不启动容器的本地开发

不设置 `REDIS_URL` / `KAFKA_BOOTSTRAP_SERVERS` 时，Redis 缓存与 Kafka 事件发布自动关闭，
仍可按原方式运行：

```bash
cd backend
uvicorn app.main:app --reload
```

后端直接托管 `frontend/`，访问 <http://127.0.0.1:8000/>。

> 说明：Compose 默认只暴露 Nginx 的 `8080`，backend / redis / kafka 不对宿主机开放。
> 需要在宿主机调试 Kafka 时，可自行在 `docker-compose.yml` 增加 EXTERNAL listener 与
> `ports` 映射，或直接使用上面的 `docker compose exec` 命令。

## Steam 账号绑定

登录后可在账号中心绑定一个 Steam 账号（`/steam/binding`）：

- `GET /steam/binding`：查询当前账号的绑定状态。
- `GET /steam/binding/preview?steam_id=...`：绑定前的只读预览。需登录，参数与绑定接口相同，返回归一化后的 SteamID64 与 Steam 公开资料：`steam_id`（17 位 SteamID64）、`personaname`（昵称）、`avatar_url`（头像）、`profile_url`（资料页链接）。该接口不写库、不触发好友请求。
- `POST /steam/binding`：绑定 Steam 账号，请求体为 `{"steam_id": "..."}`；支持 17 位 SteamID64、`steamcommunity.com/profiles/<SteamID64>` 个人资料链接、STEAM_0 或 `[U:1:...]` 格式。
- `DELETE /steam/binding`：解绑当前账号的 Steam 账号。

绑定流程为「预览 → 用户确认 → 写库」：前端先用 `GET /steam/binding/preview`
读取该 SteamID 的公开昵称与头像，在弹窗中展示头像、昵称、完整 SteamID64 与资料链接；
用户确认后才调用 `POST /steam/binding`（请求体使用预览返回的归一化 SteamID64）写入绑定，
并继续执行原有的好友请求与各模块加载。取消、关闭弹窗不会产生任何写入。

预览接口只调用 `ISteamUser/GetPlayerSummaries/v2`，需要服务端配置 `STEAM_API_KEY`，
错误码如下：

- `400`：SteamID 格式不正确（`Invalid SteamID64`）。
- `404`：Steam 上不存在该账号（`Steam profile was not found`）。
- `409`：当前账号已绑定，或该 Steam 账号已被其他账号绑定（文案与绑定接口一致）。
- `502`：Steam 拒绝账号查询（检查 `STEAM_API_KEY`）或暂时无法校验（可重试）。
- `503`：服务器未配置 `STEAM_API_KEY`，无法校验账号。
- `504`：请求 Steam 超时（可重试）。

预览阶段同样会提前做唯一性检查，抢在用户确认前返回 `409`；实际绑定仍由
`POST /steam/binding` 与数据库唯一约束兜底。

每个站点账号最多绑定一个 Steam 账号，同一个 Steam 账号也不能被多个站点账号绑定。

## Steam 好友

绑定 Steam 账号后，可读取该账号的好友列表：

- `GET /steam/friends`：实时调用 Steam Web API 同步好友列表并写入本地缓存。
- `GET /steam/friends?refresh=false`：只读取上一次同步的本地缓存。
- 好友缓存会在解绑 Steam 账号时清理。

需要配置 Steam Web API Key：

```bash
STEAM_API_KEY=你的Key
```

好友列表与玩家资料通过 `ISteamUser/GetFriendList/v1` 和
`ISteamUser/GetPlayerSummaries/v2` 获取；个人资料或好友列表为私密时接口会返回 403。

## 服务账号好友与账号匹配

需求 5 复用 AutoTrade 使用的 Steam 社区登录 Cookie 读取目标服务账号的好友列表，
再与本站各账号绑定的 SteamID64 做匹配：

- `GET /steam/service/friends`：读取服务账号好友并返回匹配结果。
  每个好友带上 `user_id` / `username`（该 Steam 已绑定站点账号时），
  顶层返回 `service_steam_id`、`friend_count`、`matched_count`、`synced_at`。
- 该接口只依赖服务账号 Cookie，不要求当前登录账号已绑定 Steam。

Cookie 配置（二选一，均支持原始 Cookie 串、JSON 导出和 Netscape cookies.txt）：

```bash
# 直接把 AutoTrade 使用的 Cookie 字符串（或 STEAM_COOKIE 变量）配置进来
STEAM_SERVICE_COOKIE=sessionid=...; steamLoginSecure=<SteamID64>||<token>; ...

# 或者指向 AutoTrade 目录中的 Cookie 文件，服务端每次请求时读取
STEAM_SERVICE_COOKIE_FILE=E:\projects\AutoTrade\<cookie 文件>
```

如果 Cookie 中没有 `steamLoginSecure`，需要额外配置服务账号的 SteamID64：

```bash
STEAM_SERVICE_STEAM_ID=7656119xxxxxxxxxx
```

未配置 `STEAM_SERVICE_COOKIE` / `STEAM_SERVICE_COOKIE_FILE` 时，会回退使用
`STEAM_STORE_SESSION_ID` + `STEAM_STORE_LOGIN_SECURE`（Steam 商店会话）。
服务账号的个人资料与好友列表必须公开，否则 Steam 会拒绝返回好友页。

## 服务账号好友请求与长期缓存

需求 6 让服务账号主动与用户绑定的 Steam 账号建立好友关系，并把服务账号好友列表
长期缓存到数据库，避免每次请求都抓取 Steam 好友页：

- `GET /steam/service/friends`：默认读取长期好友缓存；`?refresh=true` 实时回源并刷新缓存。
  响应中的 `source`（`cache` / `steam`）和 `synced_at` 表示数据来源与同步时间。
- `GET /steam/friend-requests`：当前账号的好友请求状态
  （`pending` / `accepted` / `cancelled` / `failed`）。
- `POST /steam/friend-requests`：以服务账号身份向当前账号绑定的 Steam 账号发起好友请求。
- `DELETE /steam/friend-requests`：手动取消尚未处理的好友请求。

绑定 Steam 账号后会自动尝试发起好友请求；解绑时会撤回待处理的请求。
发出去的好友请求同样占用服务账号好友位，因此请求发出后 5 分钟仍未处理会被后台任务
自动取消。后台任务还会按 TTL 刷新服务账号好友缓存。

```bash
# 以下为默认值，一般无需修改
STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS=300
STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS=300
STEAM_MAINTENANCE_INTERVAL_SECONDS=30
```

好友请求复用服务账号 Cookie 调用 Steam 社区的 `actions/AddFriendAjax`，
取消待处理请求调用 `actions/RemoveFriendAjax`（Steam 未提供公开的好友请求 API）。

## Steam 游戏大全与下单赠送

需求 7 提供「选择游戏 → 选择赠送的服务账号 → 站点侧支付 → 已加好友的服务账号赠送」的完整流程。
服务账号来自与社区奖励共用的配置文件（`STEAM_AWARD_ACCOUNT_CONFIG`），页面逐单选择，
不再用 `STEAM_SERVICE_STEAM_ID` 写死单个账号。

游戏数据来源（均使用商店公开接口，不需要 API Key）：

- `ISteamApps/GetAppList/v2`：全量 Steam 应用目录，首次访问或超过 TTL 时同步到本地
  `steam_games` 表，之后的「游戏大全」分页检索直接查本地库。
- `/api/storesearch`：按关键词实时搜索商店，返回名称、封面与当前地区价格。
- `/api/featuredcategories`：首页热销 / 新品 / 特惠推荐。
- `/api/appdetails`：单款游戏的详情与实时价格；下单时以该价格快照订单金额。

相关接口：

- `GET /steam/games/featured?provider_steam_id=`：推荐游戏；带服务账号时返回每款游戏的
  `purchasable` / `purchase_block_reason`（按该账号钱包的可用余额判断，已扣除未释放预扣）。
- `GET /steam/games?query=&page=&page_size=&provider_steam_id=`：带关键词时实时搜索商店，
  留空时分页浏览本地游戏大全；`source` 为 `steam` 或 `catalog`。
- `POST /steam/games/sync`：强制刷新本地全量游戏目录。
- `GET /steam/games/{app_id}?provider_steam_id=`：游戏详情与实时价格，并写回本地目录缓存。
- `GET /steam/gift-providers`：可选的赠送服务账号、对当前账号的资格
  （`eligible` / `reason` / `friendship_days`）与 Steam 钱包余额
  （`balance_status` / `balance_cents` / `balance_currency` / `balance_formatted`）。
- `GET /steam/gift-eligibility?provider_steam_id=&refresh=`：指定服务账号的赠送资格；
  不传 `provider_steam_id` 时使用启用列表的第一个账号。
- `POST /steam/orders`：创建待支付订单，请求体为
  `{"app_id": 123, "provider_steam_id": "7656119...", "message": "...", "signature": "..."}`。
  下单时会校验绑定、所选服务账号与收礼账号的好友关系、游戏类型与价格，并按该账号
  Steam 钱包的可用余额（实时余额减去未释放的预扣）预扣订单金额；余额未知返回 503
  `balance_unavailable`，余额不足返回 409 `insufficient_balance`，币种不一致返回 409
  `balance_currency_mismatch`。库存副本不再参与下单。订单会记录 `service_steam_id`
  与 `reserved_cents` / `reserved_currency`，支付后的赠送与重试都使用同一个账号。
- `GET /steam/orders`：当前账号的订单（`pending_payment` / `paid` / `gifted` / `cancelled`）。
- `POST /steam/orders/{id}/pay`：mock 支付模式下确认支付并立即触发赠送。
- `POST /steam/orders/{id}/cancel`：取消未支付订单并释放预扣余额。
- `POST /steam/orders/{id}/gift`：已支付但赠送失败的订单可重试赠送。
- `POST /steam/orders/payment-callback`：生产环境由外部支付系统回调确认付款，
  通过 `X-Payment-Secret` 请求头校验 `STEAM_PAYMENT_CALLBACK_SECRET`。

Steam 没有「直接下单并赠送任意游戏」的公开 API，`checkout/sendgift/<gift_id>` 只能赠送
服务账号库存中已经存在的礼物副本。支付成功后，后端会先用服务账号钱包自动购买：
`cart/addtocart`（`isgift=1`）→ 读取账户购物车并复核价格 → `checkout/inittransaction`
（`steamaccount`）→ `checkout/getfinalprice` → `checkout/finalizetransaction`，
随后在库存中匹配新出现的礼物副本并执行赠送。
自动购买默认开启，可用单笔上限、日限额、dry-run 与时间预算约束；结果无法确认时
订单保持 `paid` 并标记 `purchase_status=unconfirmed`，绝不自动重复扣款。关闭自动购买
或扣款失败时退化为「服务账号人工采购后重试赠送」。
支付回调只落支付状态后在后台履约，避免支付方等待 Steam 结账。
运维可用 `python -m app.game_cli list-paid` 查看待采购的已支付订单，采购完成后用
`python -m app.game_cli retry <order_id>` 手动触发一次赠送；自动扣款结果未确认时，
人工核对 Steam 未扣款后再用 `clear-unconfirmed <order_id>` 放回可重试状态；
`purchased` / `failed` 长时间无进展时，核对后可用 `reset-purchase <order_id>` 重置。
赠送使用服务账号的商店会话（未单独配置时复用服务账号社区 Cookie 中的
`sessionid` / `steamLoginSecure`），收礼人必须已是服务账号好友。

好友页、库存与赠送请求都按账号配置里的域名作用域构造 CookieJar（而不是扁平 Cookie
请求头），这样 Steam 的 `login.steampowered.com/jwt/refresh` 链才能把过期的
`steamLoginSecure` 刷新成新会话；扁平头会卡在 302 重定向循环里。商店会话优先取
`store.steampowered.com` 的 `sessionid` / `steamLoginSecure`，缺失时再回退到扁平
Cookie 或 `STEAM_SERVICE_STORE_SESSION_ID` / `STEAM_SERVICE_STORE_LOGIN_SECURE`。

Steam 没有钱包余额 API，服务账号余额由后端用商店会话请求
`store.steampowered.com/account/?l=english` 并解析 `#header_wallet_balance`；
结果按账号短缓存，会话失效或页面结构变化时降级为 `balance_status=unknown`，
不影响其它账号与目录浏览。

```bash
# 商店地区与语言（决定价格与展示文案）
STEAM_STORE_COUNTRY=CN
STEAM_STORE_LANGUAGE=schinese
# 本地游戏目录刷新周期（默认 7 天）
STEAM_GAME_CATALOG_TTL_SECONDS=604800
# 服务账号钱包余额缓存周期（默认 60 秒）
STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS=60
# 未支付订单的余额预扣保留时间（默认 15 分钟）
STEAM_ORDER_HOLD_SECONDS=900
# 自动购买：默认开启；单笔/日限额为 0 表示不设上限
STEAM_GAME_AUTO_PURCHASE=true
STEAM_GAME_AUTO_PURCHASE_DRY_RUN=false
STEAM_GAME_AUTO_PURCHASE_MAX_CENTS=0
STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS=0
STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS=5
STEAM_GAME_AUTO_PURCHASE_COUNTRY=
STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS=45
STEAM_GAME_AUTO_PURCHASE_GIFT_WAIT_SECONDS=10
STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS=3
STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS=60
# mock：本地验收可直接调用 /pay；callback：只接受外部支付回调
STEAM_PAYMENT_MODE=mock
STEAM_PAYMENT_CALLBACK_SECRET=支付回调共享密钥
```

## 赠送资格判断（成为好友满 30 天）

需求 8 处理 Steam 对新加好友的礼物发送限制。Steam 没有公开接口可以直接查询
「某个收礼人是否满足赠送资格」，因此本项目在下单和赠送前做保守的好友时长判断：

- `GET /steam/gift-eligibility`：返回当前绑定账号的赠送资格
  （`eligible`、`reason`、`friend_since`、`friendship_days`、`required_friend_days`、
  `source`、`eligible_at`）。
- 成为好友时间的来源优先级：
  1. `ISteamUser/GetFriendList/v1` 返回的服务账号好友 `friend_since`；
  2. 绑定账号好友缓存中服务账号的 `friend_since`；
  3. 项目内好友请求被接受/确认的时间；
  4. 项目第一次在服务账号好友缓存中看到该好友的时间。
- `POST /steam/orders` 在下单前、`deliver_order` 在赠送前都会再次校验；不满足时
  返回 409 且不预扣余额、不赠送礼物。已支付但赠送失败的订单保留 `paid` 状态，方便
  等待条件满足后重试，或在后续接入退款流程时处理。
- 如果 Steam 的 `checkout/sendgift/<gift_id>` 页面返回好友时长限制文案，
  服务端会把它识别为 `friend_duration_restricted`，订单错误统一为
  「好友时长不足」，不会误报成赠送成功。

```bash
# 成为好友满多少天后才允许赠送；设为 0 关闭检查（仍要求双方是好友）
STEAM_GIFT_MIN_FRIEND_DAYS=30
# 无法确认成为好友时间时是否放行；默认 false，即阻止下单/赠送
STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE=false
```

> 说明：Steam API 只有在服务账号好友列表公开时才返回 `friend_since`；未配置
> API Key 或读取失败时会回退到项目内记录。项目记录时间只会让好友时长估计偏短，
> 不会把不满足条件的账号误判为满足。需求 7 已预留的支付接口
> （`/steam/orders/{id}/pay`、`/steam/orders/payment-callback`）保持不变，
> 后续如果服务支持免费退款，可以在赠送失败时自动退款。

## Steam 社区奖励购买（需求 10）

登录并绑定 Steam 账号后，可以购买当前个人资料仍可获得的社区奖励（Community
Awards），由服务账号使用自己的 Steam 点数逐项赠送。收礼人固定为当前账号绑定的
SteamID；奖励默认整套全选，也允许逐项取消勾选，价格按所选奖励点数计算：

```text
price_cents = ceil(所选奖励总点数 × 每 1000 点价格（分）÷ 1000)
```

默认每 1000 点 100 分（1 元），12 个 500 点奖励即 600 分（6 元）。测试期
`free_mode` 默认开启：订单实收 0 元、立即付费并交付，同时保存按定价计算的原价快照。

相关接口（均需登录，收礼人取自绑定账号）：

- `GET /steam/awards/offer`：读取目标资料公开状态、已获得/剩余奖励、剩余总点数、
  定价以及每个启用服务账号的实时点数、已占用点数、可用点数、`selectable` 与 `reason`。
  `awards` 只包含仍可赠送的奖励；`award_catalog` 返回完整个人资料奖励目录并带
  `obtained` 标记，供前端奖励卡片灰显已获得的奖励。`target.avatar_url` 与
  `providers[].avatar_url` 优先返回本地缓存路径 `/avatars/{users|providers}/...`；
  下载失败或未配置 Web API Key 时回落 Steam 公开头像（可能为空）。

### 头像本地缓存

头像按用途分目录保存，同一 SteamID 同时是收礼用户与服务账号时互不覆盖：

```text
avatars/
  users/<steam_id>-<hash>.<ext>
  providers/<steam_id>-<hash>.<ext>
  manifest.json      # { name, path, sha256, source_url, updated_at }
```

- 目录由 `AVATAR_STORAGE_DIR` 指定（本地默认仓库根 `avatars/`，Compose 默认
  `/data/avatars`，随 `steamnest-data` 卷持久化）。
- 文件名带内容哈希，可长缓存；`manifest.json` 需 `no-cache`。
- 服务账号即使没有可用头像，也会把名称写入 manifest；前端在接口缺少昵称时回退使用。
- 开发/联调由 FastAPI 直接托管 `/avatars/`；`npm run dev:joint` 会把
  `AVATAR_STORAGE_DIR` 指向前端仓库的 `avatars/`，由 Vite 同路径托管。
- `POST /steam/awards/orders`：请求体为
  `{"provider_steam_id": "...", "reactionids": ["..."]}`；下单前复核绑定、服务账号、
  目标公开、奖励可用性、可用点数与未完成订单，返回 409 时不写订单。
  服务账号的 `selectable` 按「全部剩余奖励」计算；只勾选部分奖励时，下单会按实际
  所选点数再次校验，可用点数足够覆盖子集的账号仍可下单。
- `GET /steam/awards/orders`：当前账号的奖励订单（最新在前）。
- `POST /steam/awards/orders/{id}/pay`：`mock` 支付模式下确认付款。
- `POST /steam/awards/orders/{id}/retry`：先对账并只重试 `pending` / `failed` 项。
- `POST /steam/awards/orders/{id}/cancel`：取消未支付订单并释放点数占用。
- `POST /steam/awards/orders/payment-callback`：`callback` 模式下的外部支付回调，
  通过 `X-Payment-Secret` 校验 `STEAM_PAYMENT_CALLBACK_SECRET`。

### 赠送奖励卡片

用户端「Steam 社区奖励」区域提供与 Steam 个人资料「送出奖励」弹窗一致的奖励卡片：

- 卡片上方是服务账号选择，使用 Steam 原生圆形头像展示；头像不可用时回退为首字母，
  并显示每个账号的可用点数，点数不足或 Cookie 失效的账号会给出原因。
- 12 个社区奖励以 4 列卡片展示，包含官方奖励图标、名称与点数；hover 时尝试切换
  Steam 的动态图标，已获得的奖励会灰显并打勾，不可再次选择。
- 点击卡片可逐项选择/取消；默认全选仍可赠送的奖励。底部实时显示所选数量、所需点数、
  价格与所选服务账号的可用点数，点数不足时会阻止继续。
- 点击「继续」进入确认页，核对奖励、点数、价格与服务账号后点击「送出奖励」创建订单；
  免费模式下立即交付并展示成功卡片，收费模式下订单进入待支付状态。


订单状态：`pending_payment → paid → delivered / partially_delivered / failed`，
`pending_payment → cancelled`。交付调用 Steam Loyalty API 的 `AddReaction`：

- 并发 `STEAM_AWARD_DELIVERY_CONCURRENCY`（默认 2）个请求在飞，有空位立即补下一个，
  不再按固定间隔 sleep；
- 单项失败自动重试 `STEAM_AWARD_DELIVERY_RETRIES`（默认 3）次，错误信息带尝试次数；
- `AddReaction` 返回 HTTP 200 但 `success: false` / `eresult != 1` 时视为业务失败，
  会改用 `input_json` 形式再试一次，并把 Steam 的提示写进条目错误；
- 交付前回查 `GetReactions` 对账（解析 `response.reactionids`），交付后每隔约 1.2 秒
  最多回查 3 次，只有确认出现的 `reactionid` 才标记 `sent`；
- 读取订单列表时对 `failed` / `partially_delivered` 订单做一次只读对账（同一
  服务账号 + 收礼账号节流 30 秒），把 Steam 上已存在的奖励补记为 `sent`，
  不会触发新的赠送；
- 最终未成功的条目保留 `failed` 状态、错误信息与尝试时间，用于后续补发
  （`POST /steam/awards/orders/{id}/retry`）或按 `points_cost` 退费。

`AddReaction` 不可撤销，失败不自动退款。

服务账号配置（Cookie 只放服务器文件，禁止提交到仓库或写日志）：

本地直接 `uvicorn` 启动时，后端会自动读取仓库根目录的 `.env`（docker 部署走 compose 的
`env_file`）。把 `backend/config_sample/ServiceAccount.json` 复制为
`backend/config/ServiceAccount.json`（已被 `.gitignore` 忽略，只放本地）并填入账号；
社区奖励与好友请求 / 赠送共用这一份文件，两个变量指向同一路径：

```bash
# 模板格式：{steamid: {nickname, cookie: [{name, value, domain, ...}], api-key}}
# 也支持 [{nickname, steamid, cookie: [...]}]、AutoTrade 的 {steamid: [cookie...]}
# 以及裸 Cookie 数组 [{name, value, domain, ...}, ...]
STEAM_AWARD_ACCOUNT_CONFIG=E:\projects2\SteamNest\backend\config\ServiceAccount.json
STEAM_SERVICE_COOKIE_FILE=E:\projects2\SteamNest\backend\config\ServiceAccount.json
# 好友请求 / 赠送使用的服务账号；账号文件里有多于一个账号时必填
STEAM_SERVICE_STEAM_ID=7656119xxxxxxxxxx
# 只启用指定 SteamID64（逗号分隔）；留空时启用配置文件中的全部账号
STEAM_AWARD_PROVIDER_STEAM_IDS=7656119xxxxxxxxxx
# 可选；未配置账号文件时回退到 STEAM_SERVICE_COOKIE / STEAM_SERVICE_COOKIE_FILE
STEAM_AWARD_POINTS_CACHE_TTL_SECONDS=60
STEAM_AWARD_ORDER_HOLD_SECONDS=900
STEAM_AWARD_DELIVERY_CONCURRENCY=2
STEAM_AWARD_DELIVERY_RETRIES=3
STEAM_AWARD_REQUEST_TIMEOUT_SECONDS=30
STEAM_AWARD_DELIVERY_INTERVAL_SECONDS=1.5   # 已弃用，仅为兼容旧配置保留
```

定价管理（独立 `X-Admin-Token`，前端 token 只存 sessionStorage）：

- `GET /admin/awards/pricing`：读取 `free_mode`、`currency`（固定 CNY）与
  `price_cents_per_1000_points`。
- `PUT /admin/awards/pricing`：修改免费开关与每 1000 点价格，只影响新订单。
- 未配置 `STEAM_ADMIN_TOKEN` 时返回 503，token 错误返回 401。

```bash
STEAM_ADMIN_TOKEN=强随机管理密钥
```

社区奖励由 `ILoyaltyRewardsService` 的 `GetSummary` / `GetReactionConfig` /
`GetReactions` / `AddReaction` 实现，webapi token 从
`store.steampowered.com/points/shop/c/awards/` 的 `data-loyaltystore` 中解析，
失败时回退社区聊天 token。该接口属于 Steam 内部接口，字段或 token 提取方式变化时
需要更新 `backend/app/award_service.py`。当前版本只支持人民币国内渠道，不判断地区、
不提供美元定价；多进程部署时点数占用锁需替换为数据库/分布式锁。

## 管理后台与功能开关（需求 9）

管理后台用于控制付费服务的上线状态，页面地址为 <http://127.0.0.1:8000/admin.html>。
管理员与站点用户完全独立：使用单独的 `admin_users` / `admin_tokens` 表，站点注册不会
产生管理员，管理员 Token 也不会覆盖或复用站点用户 Token。管理后台不提供注册或管理员
管理入口，账号只能由运维在服务器本地预先创建。

功能开关固定为两个 key（由 `backend/app/features.py` 的 `FEATURE_DEFINITIONS` 定义），
首次启动时写入默认值 `false`；启动时只补齐缺失的 key，不覆盖数据库已有值：

| key | 名称 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `game_shop` | 游戏出售 | `false` | 游戏商店的搜索、推荐、大全、详情与下单 |
| `community_rewards` | 社区奖励 | `false` | 需求 10 上线后生效；目前没有对应接口 |

Steam 绑定、好友、好友请求、赠送资格查询等免费功能不受开关影响。

### 创建与重置管理员

在 `backend/` 目录、使用与服务器相同的 `DATABASE_URL` 执行（密码通过 `getpass`
交互输入两次，命令输出与数据库都不会出现明文密码）：

```bash
python -m app.admin_cli create-admin <username>   # 已存在时报错，不覆盖原密码
python -m app.admin_cli reset-password <username> # 更新密码并使旧 Token 失效
python -m app.admin_cli list-admins
```

管理员登录 Token 有效期与站点用户一致（`ACCESS_TOKEN_EXPIRE_DAYS`），每个管理员只保留
一个有效 Token。`/admin.html` 本身是公开静态页面，却没有登录限流、MFA 或 IP 限制；
部署时建议置于内网或反向代理访问控制之后，并使用强密码。

### 接口

公开只读（无需登录，只暴露布尔值）：

- `GET /features`：返回 `{"features": {"game_shop": false, "community_rewards": false}}`。

管理员接口（`Authorization: Bearer <admin token>`）：

- `POST /admin/login`：请求体 `{"username", "password"}`，返回 bearer Token；用户名不存在
  或密码错误统一返回 401。
- `POST /admin/logout`：注销当前管理员 Token，返回 204。
- `GET /admin/me`：当前管理员信息。
- `GET /admin/features`：两个开关的当前状态、最近更新时间与操作管理员。
- `PATCH /admin/features/{key}`：请求体 `{"enabled": true|false}`；未知 key 返回 404。
  开关实时读库，保存后立即生效，无需重启服务。

### `game_shop=false` 时的影响

被阻断并返回 403 `Feature is disabled: game_shop` 的接口（停止新的浏览与下单）：

- `GET /steam/games`
- `GET /steam/games/featured`
- `GET /steam/games/{app_id}`
- `POST /steam/games/sync`
- `POST /steam/orders`

保持原有行为、不因开关新增 403 的接口（存量订单仍可查看与履约）：

- `GET /steam/orders`
- `POST /steam/orders/{id}/pay`
- `POST /steam/orders/{id}/cancel`
- `POST /steam/orders/{id}/gift`
- `POST /steam/orders/payment-callback`
- `GET /steam/gift-eligibility` 及其余免费功能接口

用户端在 `game_shop=false` 时隐藏游戏搜索、推荐、大全、购买控件与赠送资格提示，显示
「游戏出售服务暂未开放」；「我的订单」区域与存量订单保持可见。前端启动时调用
`GET /features`，请求失败时按 `false` 降级。

### 约定

新增付费功能时必须同时在 `FEATURE_DEFINITIONS` 中登记 key，并在对应接口上使用
`Depends(require_feature("<key>"))`，否则开关会被绕过。`community_rewards` 目前只是
预留 key；需求 10 的新接口必须复用 `require_feature("community_rewards")` 才会生效。
开关只新增表，不修改 `users` 等既有表；SQLite 与 `create_all` 只适合新增表，后续修改
`feature_flags` / `admin_users` 的列结构需要 Alembic 或手工迁移。

## 参考记录

`docs/steam-ai-reference.md` 记录了本次 Steam 好友、余额结账与游戏赠送逻辑所参考的
接口细节、实现映射和已知限制。