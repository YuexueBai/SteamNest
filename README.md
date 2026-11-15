# SteamNest

## 账号验收页面

启动 FastAPI 后访问 <http://127.0.0.1:8000/>，即可在页面上完成账号注册、登录和退出验收。
前端文件位于 `frontend/`（`index.html`、`app.js`、`styles.css`、`tokens.css`），由后端同源托管。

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

## 游戏赠送

赠送记录与 Steam 库存礼物副本：

- `GET /steam/gifts/inventory`：列出绑定账号 Steam 库存（app 753 / context 1）中
  未拆开的礼物副本，`gift_id` 来自礼物详情里的 `checkout/sendgift/<gift_id>` 链接。
- `POST /steam/gifts`：把礼物副本赠送给 Steam 好友，请求体为
  `{"gift_id": "...", "recipient_steam_id": "...", "message": "...", "signature": "..."}`。
  `recipient_steam_id` 支持 SteamID64 / 个人资料链接 / STEAM_0 / `[U:1:...]`；
  收礼人必须是绑定账号的 Steam 好友（已同步好友列表时可校验）。
- `GET /steam/gifts`：当前账号的赠送记录（`pending` / `sent` / `failed`）。

Steam 没有公开的赠送 API，实际赠送复用已登录 Steam 商店的会话，调用
`POST /checkout/sendgift/<gift_id>`。请在服务器上配置：

```bash
STEAM_STORE_SESSION_ID=浏览器 Cookie 中的 sessionid
STEAM_STORE_LOGIN_SECURE=浏览器 Cookie 中的 steamLoginSecure（形如 <SteamID64>||<token>）
```

其他可选配置：`STEAM_WEB_API_BASE`、`STEAM_COMMUNITY_BASE`、`STEAM_STORE_BASE`、
`STEAM_HTTP_TIMEOUT_SECONDS`（默认 10 秒）。

注意：商店会话等同于账号登录态，请仅部署在可信环境并妥善保管；赠送失败时记录会保留
`failed` 状态和错误原因，可据此排查礼物 ID、好友关系或会话是否过期。
服务端还会解析 `steamLoginSecure` 中的 SteamID64，确保商店会话属于当前绑定的 Steam 账号，
避免用服务器账号给任意绑定账号的好友送礼。

## Steam 游戏大全与下单赠送

需求 7 提供「选择游戏 → 站点侧支付 → 已加好友的服务账号赠送」的完整流程。

游戏数据来源（均使用商店公开接口，不需要 API Key）：

- `ISteamApps/GetAppList/v2`：全量 Steam 应用目录，首次访问或超过 TTL 时同步到本地
  `steam_games` 表，之后的「游戏大全」分页检索直接查本地库。
- `/api/storesearch`：按关键词实时搜索商店，返回名称、封面与当前地区价格。
- `/api/featuredcategories`：首页热销 / 新品 / 特惠推荐。
- `/api/appdetails`：单款游戏的详情与实时价格；下单时以该价格快照订单金额。

相关接口：

- `GET /steam/games/featured`：推荐游戏（带服务账号可用礼物数量）。
- `GET /steam/games?query=&page=&page_size=`：带关键词时实时搜索商店，留空时分页浏览
  本地游戏大全；`source` 为 `steam` 或 `catalog`。
- `POST /steam/games/sync`：强制刷新本地全量游戏目录。
- `GET /steam/games/{app_id}`：游戏详情与实时价格，并写回本地目录缓存。
- `POST /steam/orders`：创建待支付订单，请求体为 `{"app_id": 123, "message": "...", "signature": "..."}`。
  下单时会校验绑定、服务账号好友关系、游戏类型与价格，并从服务账号库存中原子锁定
  一份同 appid 的礼物副本；库存不足返回 409。
- `GET /steam/orders`：当前账号的订单（`pending_payment` / `paid` / `gifted` / `cancelled`）。
- `POST /steam/orders/{id}/pay`：mock 支付模式下确认支付并立即触发赠送。
- `POST /steam/orders/{id}/cancel`：取消未支付订单并释放礼物副本。
- `POST /steam/orders/{id}/gift`：已支付但赠送失败的订单可重试赠送。
- `POST /steam/orders/payment-callback`：生产环境由外部支付系统回调确认付款，
  通过 `X-Payment-Secret` 请求头校验 `STEAM_PAYMENT_CALLBACK_SECRET`。

Steam 没有「直接下单并赠送任意游戏」的公开 API，`checkout/sendgift/<gift_id>` 只能赠送
服务账号库存中已经存在的礼物副本，因此下单的前提是服务账号库存里有对应游戏。
赠送使用服务账号的商店会话（未单独配置时复用服务账号社区 Cookie 中的
`sessionid` / `steamLoginSecure`），收礼人必须已是服务账号好友。

```bash
# 商店地区与语言（决定价格与展示文案）
STEAM_STORE_COUNTRY=CN
STEAM_STORE_LANGUAGE=schinese
# 本地游戏目录刷新周期（默认 7 天）
STEAM_GAME_CATALOG_TTL_SECONDS=604800
# 未支付订单锁定礼物的时间（默认 15 分钟）
STEAM_ORDER_HOLD_SECONDS=900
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
  返回 409 且不锁定/不赠送礼物。已支付但赠送失败的订单保留 `paid` 状态，方便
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
- `POST /steam/awards/orders`：请求体为
  `{"provider_steam_id": "...", "reactionids": ["..."]}`；下单前复核绑定、服务账号、
  目标公开、奖励可用性、可用点数与未完成订单，返回 409 时不写订单。
- `GET /steam/awards/orders`：当前账号的奖励订单（最新在前）。
- `POST /steam/awards/orders/{id}/pay`：`mock` 支付模式下确认付款。
- `POST /steam/awards/orders/{id}/retry`：先对账并只重试 `pending` / `failed` 项。
- `POST /steam/awards/orders/{id}/cancel`：取消未支付订单并释放点数占用。
- `POST /steam/awards/orders/payment-callback`：`callback` 模式下的外部支付回调，
  通过 `X-Payment-Secret` 校验 `STEAM_PAYMENT_CALLBACK_SECRET`。

订单状态：`pending_payment → paid → delivered / partially_delivered / failed`，
`pending_payment → cancelled`。交付调用 Steam Loyalty API 的 `AddReaction`：

- 并发 `STEAM_AWARD_DELIVERY_CONCURRENCY`（默认 2）个请求在飞，有空位立即补下一个，
  不再按固定间隔 sleep；
- 单项失败自动重试 `STEAM_AWARD_DELIVERY_RETRIES`（默认 3）次，错误信息带尝试次数；
- 交付前回查 `GetReactions` 对账，交付后再次回查，只有确认出现的 `reactionid` 才标记
  `sent`；
- 最终未成功的条目保留 `failed` 状态、错误信息与尝试时间，用于后续补发
  （`POST /steam/awards/orders/{id}/retry`）或按 `points_cost` 退费。

`AddReaction` 不可撤销，失败不自动退款。

服务账号配置（Cookie 只放服务器文件，禁止提交到仓库或写日志）：

```bash
# 参考脚本格式：[{nickname, steamid, cookie: [...]}] 或 AutoTrade 的 {steamid: [cookie...]}
STEAM_AWARD_ACCOUNT_CONFIG=E:\secrets\award_accounts.json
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

Steam 绑定、好友、好友请求、赠送自己库存礼物、赠送资格查询等免费功能不受开关影响。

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

`docs/steam-ai-reference.md` 记录了本次 Steam 好友、库存礼物与游戏赠送逻辑所参考的
接口细节、实现映射和已知限制。